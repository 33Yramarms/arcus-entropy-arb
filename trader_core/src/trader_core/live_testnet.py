"""Sprint 6A: Arcus + Lighter (RH) TESTNET continuous session — Sans-I/O orchestration (no network imports).

    testnet WS books (live_transport, read-only) -> MultiVenueAggregator
        -> CappedDecisionLoop -> RiskEngine -> PairCoordinator -> OrderManager (SQLite WAL store, owned by the script)
        -> gateway:  ShadowGateway (default, zero venue orders)  |  LiveGateway (async bridge to the execution adapters)

The script ``scripts/run_testnet_live.py`` owns sockets, the SystemClock, the store and the files; tests drive the same
:class:`TestnetLiveSession` with a FakeClock and stub executors.

Safety structure
* ``--shadow`` (default): the OMS gateway is :class:`ShadowGateway`, which holds NO execution adapter; every intended
  order is recorded and answered with a local REJECT ("shadow: not submitted"). Execution adapters handed to the session
  in shadow mode are wrapped in :class:`ShadowExecution`, whose order verbs raise :class:`ShadowSubmitRefused` (only the
  dead man's switch may pass through, and only with ``--arm-dms``).
* ``--live`` needs ``--i-understand-testnet-live``; q_usd <= 50, slippage <= 500 bps, testnet hosts / chain 300 only.
* Dead man's switch: :class:`DeadManSwitchManager` renews per venue window (Arcus 60 s, Lighter 360 s); after
  ``dms_halt_failures`` consecutive renewal failures on any venue the session HALTS (kill switch, no new opens,
  cancel everything, then the normal shutdown flatten).
* Reconciliation: every ``reconcile_ms`` the session drains ``poll_events`` (the adapters' ``ingest_ws_frame`` hook),
  queries every open order (``query_order``) and turns the venue view into OMS events. Fill prices / fees come from the
  venue fill feeds (Lighter ``/api/v1/trades`` with the 1e-6 fee scale, Arcus ``GET /v1/fills``). If a venue reports
  filled quantity that no fill row covers within ``terminal_poll_ms`` (Lighter's ~20 s terminal index lag), the
  remainder is SYNTHESIZED at the order's protective limit with fee 0 and flagged in the report; later real rows for
  that order are ignored so the OMS can never overfill.
* Shutdown (signal / timeout / max-cycles / halt): stop opens -> cancel all open orders -> reduce-only IOC flatten of
  every residual venue position (live: from ``query_positions``) -> verify zero -> ``disarm_all`` -> report.
  Exit codes: 0 ok, 2 flatten verification failed, 3 halted by the DMS breaker (flatten ok).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Awaitable, Callable, Coroutine, Mapping, Sequence

from trader_core.aggregator import MultiVenueAggregator
from trader_core.clock import Clock
from trader_core.coordinator import ACTIVE, CoordinatorConfig, GroupStatus, PairCoordinator
from trader_core.dead_man_switch import DMS_MAX_FAILURES, DeadManSwitchManager
from trader_core.dec import ZERO, dstr, floor_to_step
from trader_core.decision_loop import DecisionLoop, DecisionLoopConfig
from trader_core.evaluator import EvaluatorConfig, evaluate_all
from trader_core.exec_base import BusinessRejectError, EnvironmentGuard, EnvironmentViolation, VenuePosition, redact
from trader_core.models import Opportunity, OpportunityStatus, Side, VenueId
from trader_core.oms import (ARCUS_MIN_GTT_AHEAD_MS, TERMINAL, EventKind, ExchangeEvent, FillReport, LegRole,
                             OmsConfig, OmsStore, OrderManager, OrderRequest, OrderSnapshot, OrderStatus, OrderType,
                             QueryResult, TimeInForce, VenueOrderState, lighter_order_expiry)
from trader_core.order_align import protective_ioc_price
from trader_core.registry import InstrumentRegistry
from trader_core.replay import ReplayMetrics
from trader_core.risk import RiskEngine, RiskLimits, StablecoinPegState

S = OrderStatus

Q_USD_DEFAULT = Decimal(20)
Q_USD_MAX = Decimal(50)
MAX_CYCLES_DEFAULT = 2
DURATION_S_DEFAULT = 300
SLIPPAGE_BPS_DEFAULT = 50
SLIPPAGE_BPS_MAX = 500
LIGHTER_RH_TESTNET_CHAIN_ID = 300
LIGHTER_RH_TESTNET_BTC_MARKET_ID = 4096
TERMINAL_POLL_MS = 20_000          # Lighter RH testnet: terminal order rows can take ~20 s to be indexed
NOT_FOUND_GRACE_MS = 30_000        # > TERMINAL_POLL_MS: "not found" only counts after this
RECONCILE_MS_DEFAULT = 3_000
STEP_MS_DEFAULT = 250
DRAIN_TIMEOUT_MS = 30_000
SHADOW_REASON = "shadow: not submitted"
LIVE_TESTNET_DISCLAIMER = ("TESTNET ONLY. Shadow mode sends zero orders (intended orders are logged). Live mode sends "
                           "real TESTNET orders capped by q_usd <= 50 and max_cycles; no mainnet host / chain id / "
                           "market id is ever used.")

EXIT_OK = 0
EXIT_FLATTEN_FAILED = 2
EXIT_HALTED = 3


class LiveConfigError(ValueError):
    """A refused runner configuration (limit / flag / environment)."""


class ShadowSubmitRefused(RuntimeError):
    """Raised by :class:`ShadowExecution` for every order verb: shadow mode never reaches a venue order endpoint."""


# ---------------------------------------------------------------------------------------------- limit checks
def check_q_usd(value: Any) -> Decimal:
    q = value if isinstance(value, Decimal) else Decimal(str(value))
    if not q.is_finite() or q <= ZERO:
        raise LiveConfigError(f"--q-usd must be positive, got {value!r}")
    if q > Q_USD_MAX:
        raise LiveConfigError(f"--q-usd {q} exceeds the hard cap {Q_USD_MAX}")
    return q


def check_slippage_bps(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise LiveConfigError("--slippage-bps must be a number")
    b = value if isinstance(value, Decimal) else Decimal(str(value))
    if not b.is_finite() or b < ZERO or b > SLIPPAGE_BPS_MAX:
        raise LiveConfigError(f"--slippage-bps must be within [0, {SLIPPAGE_BPS_MAX}], got {value!r}")
    return b


def check_positive_int(name: str, value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise LiveConfigError(f"{name} must be a positive int, got {value!r}")
    return value


def check_mode_flags(*, live: bool, i_understand: bool) -> str:
    if live and not i_understand:
        raise LiveConfigError("--live requires --i-understand-testnet-live")
    return "live" if live else "shadow"


def check_testnet_urls(guard: EnvironmentGuard, urls: Mapping[VenueId, str], *,
                       lighter_chain_id: int = LIGHTER_RH_TESTNET_CHAIN_ID) -> dict[VenueId, str]:
    """Every URL through the guard (mainnet hosts refused) and the Lighter chain id (304 refused)."""
    if getattr(guard, "env", None) != "testnet":
        raise EnvironmentViolation("the live runner is testnet-only")
    out = {}
    for v, u in urls.items():
        guard.check_endpoint(v, u)
        out[v] = u
    if VenueId.LIGHTER in urls:
        guard.check_chain_id(VenueId.LIGHTER, lighter_chain_id)
    return out


def check_registry_testnet(registry: InstrumentRegistry, symbol: str = "BTC") -> None:
    """BTC must carry the RH testnet market id (never a mainnet id such as 1)."""
    lst = registry.listing(VenueId.LIGHTER, symbol)
    if lst is None:
        raise LiveConfigError(f"no Lighter listing for {symbol}")
    if symbol.upper() == "BTC" and lst.market_id != LIGHTER_RH_TESTNET_BTC_MARKET_ID:
        raise EnvironmentViolation(f"Lighter BTC market_id {lst.market_id} is not the RH testnet id "
                                   f"{LIGHTER_RH_TESTNET_BTC_MARKET_ID} (refusing a mainnet id / book)")
    if registry.listing(VenueId.ARCUS, symbol) is None:
        raise LiveConfigError(f"no Arcus listing for {symbol}")


# ---------------------------------------------------------------------------------------------- shadow
class ShadowExecution:
    """Shadow wrapper around a real execution adapter (or none): order verbs RAISE, account reads are empty.

    ``set_dead_man_switch`` is forwarded to the inner adapter only when ``allow_dms`` (``--arm-dms``)."""

    def __init__(self, venue: VenueId, inner: Any = None, *, allow_dms: bool = False) -> None:
        self.venue, self.inner, self.allow_dms = venue, inner, allow_dms
        self.environment = "testnet"
        self.refused = 0

    async def submit_order(self, order: OrderSnapshot) -> None:
        self.refused += 1
        raise ShadowSubmitRefused(f"shadow mode: {order.client_order_id} was not submitted")

    async def cancel_order(self, order: OrderSnapshot) -> None:
        self.refused += 1
        raise ShadowSubmitRefused(f"shadow mode: cancel of {order.client_order_id} was not sent")

    async def query_order(self, client_order_id: str) -> QueryResult:
        return QueryResult(found=None)

    async def poll_events(self, now_ms: int) -> list[ExchangeEvent]:
        return []

    async def query_positions(self) -> tuple[VenuePosition, ...]:
        return ()

    async def query_balances(self) -> tuple[Any, ...]:
        return ()

    async def set_dead_man_switch(self, deadline_ms: int | None) -> Any:
        if not self.allow_dms or self.inner is None:
            self.refused += 1
            raise ShadowSubmitRefused("shadow mode: dead man's switch not armed (pass --arm-dms)")
        return await self.inner.set_dead_man_switch(deadline_ms)

    async def aclose(self) -> None:
        close = getattr(self.inner, "aclose", None)
        if close is not None:
            await close()


def _q(x: Decimal) -> str:
    """Decimal quantity as text; any zero is written ``"0"``."""
    return "0" if x == ZERO else (dstr(x) or "0")


def intended_row(order: OrderSnapshot, now_ms: int) -> dict[str, Any]:
    r = order.request
    return {"ts_ms": now_ms, "client_order_id": order.client_order_id, "venue": r.venue.value,
            "symbol": r.canonical_symbol, "native": r.native_symbol, "side": r.side.value, "qty": dstr(r.qty),
            "price": dstr(r.price), "tif": r.tif.value, "type": r.order_type.value, "reduce_only": r.reduce_only,
            "role": r.role.value, "group_id": r.group_id, "expiry_ms": r.expiry_ms}


class ShadowGateway:
    """OMS gateway for shadow mode. Holds no execution adapter: structurally cannot send an order."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.intended: list[dict[str, Any]] = []
        self.cancels: list[str] = []
        self._events: list[ExchangeEvent] = []

    def submit(self, order: OrderSnapshot) -> None:
        now = self.clock.now_ms()
        self.intended.append(intended_row(order, now))
        self._events.append(ExchangeEvent(EventKind.REJECT, order.venue, order.client_order_id, now,
                                          reason=SHADOW_REASON))

    def cancel(self, order: OrderSnapshot) -> None:
        now = self.clock.now_ms()
        self.cancels.append(order.client_order_id)
        self._events.append(ExchangeEvent(EventKind.CANCELED, order.venue, order.client_order_id, now,
                                          reason=SHADOW_REASON))

    def query(self, venue: VenueId, client_order_id: str) -> QueryResult:
        return QueryResult(found=None)

    def has_events(self) -> bool:
        return bool(self._events)

    def poll(self, now_ms: int) -> list[ExchangeEvent]:
        ev, self._events = self._events, []
        return ev

    async def flush(self, timeout_ms: int | None = None, *, preempt_on_event: bool = False) -> None:
        return None


# ---------------------------------------------------------------------------------------------- live bridge
@dataclass
class _Cached:
    ts_ms: int
    result: QueryResult
    covered: bool


class LiveGateway:
    """Synchronous OMS gateway bridged to the async execution adapters.

    ``submit`` / ``cancel`` schedule adapter calls on the running loop (awaited by :meth:`flush` every tick). A venue
    business reject becomes a REJECT / CANCEL_REJECTED event; any other failure leaves the outcome UNKNOWN for the
    OMS timeouts + reconciliation (never re-sent). ``query`` answers from the session's reconciliation cache; while
    the venue reports fills we have not applied yet the answer is "working" so the OMS cannot drop them."""

    def __init__(self, clock: Clock, adapters: Mapping[VenueId, Any]) -> None:
        self.clock, self.adapters = clock, dict(adapters)
        self._pending: list[asyncio.Future[Any]] = []
        self._inflight: set[asyncio.Future[Any]] = set()
        self._event_signal: asyncio.Event | None = None
        self._events: list[ExchangeEvent] = []
        self._cache: dict[str, _Cached] = {}
        self._sent_ms: dict[str, int] = {}
        self.submits: list[dict[str, Any]] = []
        self.cancels: list[str] = []
        self.errors: list[str] = []

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        self._pending.append(asyncio.ensure_future(coro))

    def submit(self, order: OrderSnapshot) -> None:
        now = self.clock.now_ms()
        self._sent_ms[order.client_order_id] = now
        self.submits.append(intended_row(order, now))
        self._spawn(self._submit(order))

    def cancel(self, order: OrderSnapshot) -> None:
        self.cancels.append(order.client_order_id)
        self._spawn(self._cancel(order))

    async def _submit(self, order: OrderSnapshot) -> None:
        try:
            await self.adapters[order.venue].submit_order(order)
        except BusinessRejectError as exc:
            self.push(ExchangeEvent(EventKind.REJECT, order.venue, order.client_order_id, self.clock.now_ms(),
                                    reason=redact(str(exc))[:200]))
        except Exception as exc:  # noqa: BLE001 — unknown outcome: reconcile, never resend
            self.errors.append(f"submit {order.client_order_id}: {type(exc).__name__}: {redact(str(exc))[:200]}")

    async def _cancel(self, order: OrderSnapshot) -> None:
        try:
            await self.adapters[order.venue].cancel_order(order)
        except BusinessRejectError as exc:
            self.push(ExchangeEvent(EventKind.CANCEL_REJECTED, order.venue, order.client_order_id,
                                    self.clock.now_ms(), reason=redact(str(exc))[:200]))
        except Exception as exc:  # noqa: BLE001
            self.errors.append(f"cancel {order.client_order_id}: {type(exc).__name__}: {redact(str(exc))[:200]}")

    def has_events(self) -> bool:
        return bool(self._events)

    def _reap_inflight(self) -> None:
        done = [task for task in self._inflight if task.done()]
        for task in done:
            self._inflight.discard(task)
            if not task.cancelled():
                task.exception()

    async def flush(self, timeout_ms: int | None = None, *, preempt_on_event: bool = False) -> None:
        if timeout_ms is None and not preempt_on_event:
            while self._pending or self._inflight:
                batch = list(self._pending) + list(self._inflight)
                self._pending.clear()
                self._inflight.clear()
                await asyncio.gather(*batch, return_exceptions=True)
            return
        fresh = self._pending
        self._pending = []
        self._inflight.update(fresh)
        self._reap_inflight()
        wait_set = {task for task in fresh if not task.done()}
        if not wait_set:
            if self._inflight:
                await asyncio.sleep(0)
                self._reap_inflight()
            return
        if preempt_on_event and self._events:
            await asyncio.sleep(0)
            self._reap_inflight()
            return
        timeout = None if timeout_ms is None else max(0, timeout_ms / 1000)
        if not preempt_on_event:
            await asyncio.wait(wait_set, timeout=timeout, return_when=asyncio.ALL_COMPLETED)
            self._reap_inflight()
            return
        ev = asyncio.Event()
        self._event_signal = ev
        ev_task = asyncio.create_task(ev.wait())
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        try:
            remaining = set(wait_set)
            while remaining and not ev.is_set():
                rem_t = None if deadline is None else max(0, deadline - asyncio.get_running_loop().time())
                if rem_t is not None and rem_t <= 0:
                    break
                done, _ = await asyncio.wait(
                    remaining | {ev_task},
                    timeout=rem_t,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    break
                remaining -= done
        finally:
            if self._event_signal is ev:
                self._event_signal = None
            if not ev_task.done():
                ev_task.cancel()
                try:
                    await ev_task
                except asyncio.CancelledError:
                    pass
            self._reap_inflight()

    def push(self, ev: ExchangeEvent) -> None:
        self._events.append(ev)
        if self._event_signal is not None:
            self._event_signal.set()

    def remember(self, client_order_id: str, result: QueryResult, *, covered: bool) -> None:
        self._cache[client_order_id] = _Cached(self.clock.now_ms(), result, covered)

    def query(self, venue: VenueId, client_order_id: str) -> QueryResult:
        hit = self._cache.get(client_order_id)
        sent = self._sent_ms.get(client_order_id)
        if hit is None or (sent is not None and hit.ts_ms < sent):
            return QueryResult(found=None, next_nonce=None)
        vs = hit.result.found
        if vs is not None and not hit.covered:
            vs = VenueOrderState(vs.client_order_id, S.ACKED, vs.filled_qty, (), vs.exchange_order_id,
                                 "venue fills not applied yet")
            return QueryResult(found=vs, next_nonce=hit.result.next_nonce)
        return hit.result

    def poll(self, now_ms: int) -> list[ExchangeEvent]:
        ev, self._events = self._events, []
        return ev


FillSource = Callable[[], Awaitable[Sequence[FillReport]]]


# ---------------------------------------------------------------------------------------------- decision cap
class CappedDecisionLoop(DecisionLoop):
    """DecisionLoop restricted to ONE symbol, at most ``max_opens`` opens, and no opens while the kill switch is on.

    Same selection rules as :meth:`DecisionLoop.pick_candidate` (low-wear cadence / arbitrage threshold), filtered to
    ``symbol`` so the shutdown flatten (which reads that symbol's venue positions) covers everything we can open."""

    def __init__(self, *args: Any, max_opens: int, symbol: str, max_attempts: int | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.max_opens = max_opens
        self.max_attempts = max_attempts
        self.symbol = symbol.upper()
        self._confirm_key: tuple[Any, ...] | None = None
        self._confirm_streak: int = 0

    @property
    def opens(self) -> int:
        return sum(1 for e in self.events if e.action == "open")

    @property
    def non_aborted_cycles(self) -> int:
        return sum(1 for g in self.co.groups.values() if g.status is not GroupStatus.ABORTED)

    @property
    def cap_reached(self) -> bool:
        if self.max_attempts is None:
            return self.opens >= self.max_opens
        return self.non_aborted_cycles >= self.max_opens or self.opens >= self.max_attempts

    def pick_candidate(self, now: int) -> Opportunity | None:
        if self.cap_reached or self.risk.kill_switch.engaged:
            return None
        st = self.agg.state()
        res = evaluate_all(st, self.registry, [self.cfg.q_usd], self.basis.snapshot(now), self.ev_cfg)
        self.basis.observe(st, self.registry, self.cfg.q_usd)
        busy = {g.symbol for g in self.co.groups.values() if g.status in ACTIVE or g.status is GroupStatus.OPEN}
        if self.symbol in busy:
            self._confirm_key = None
            self._confirm_streak = 0
            return None
        if self.cfg.policy == "arbitrage":
            chosen: Opportunity | None = None
            for o in res.arbitrage:
                if o.canonical_symbol == self.symbol and o.status is OpportunityStatus.OK \
                        and self.pair_allowed(o.pair) and (o.risk_adjusted_net_bps or ZERO) > self.cfg.min_net_bps:
                    chosen = o
                    break
            if chosen is None:
                self._confirm_key = None
                self._confirm_streak = 0
                return None
            need = max(1, int(self.cfg.open_confirm_ticks))
            if need <= 1:
                return chosen
            key = (chosen.canonical_symbol, chosen.buy_venue, chosen.sell_venue, chosen.execution_mode)
            if key == self._confirm_key:
                self._confirm_streak += 1
            else:
                self._confirm_key = key
                self._confirm_streak = 1
            if self._confirm_streak < need:
                return None
            self._confirm_key = None
            self._confirm_streak = 0
            return chosen
        if now - self.last_open_ms < self.cfg.every_ms:
            return None
        for o in res.low_wear_hedge:
            if o.canonical_symbol == self.symbol \
                    and o.status in (OpportunityStatus.OK, OpportunityStatus.BASIS_WARMUP) \
                    and o.net_bps is not None and self.pair_allowed(o.pair):
                return o
        return None


# ---------------------------------------------------------------------------------------------- session
@dataclass
class FlattenResult:
    attempted: bool
    ok: bool
    before: dict[str, str] = field(default_factory=dict)
    after: dict[str, str] = field(default_factory=dict)
    orders: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SessionLimits:
    q_usd: Decimal = Q_USD_DEFAULT
    max_cycles: int = MAX_CYCLES_DEFAULT
    duration_ms: int = DURATION_S_DEFAULT * 1000
    slippage_bps: Decimal = Decimal(SLIPPAGE_BPS_DEFAULT)
    reconcile_ms: int = RECONCILE_MS_DEFAULT
    step_ms: int = STEP_MS_DEFAULT
    terminal_poll_ms: int = TERMINAL_POLL_MS
    drain_timeout_ms: int = DRAIN_TIMEOUT_MS
    dms_halt_failures: int = DMS_MAX_FAILURES

    def __post_init__(self) -> None:
        check_q_usd(self.q_usd)
        check_slippage_bps(self.slippage_bps)
        for n in ("max_cycles", "duration_ms", "reconcile_ms", "step_ms", "terminal_poll_ms", "drain_timeout_ms",
                  "dms_halt_failures"):
            check_positive_int(n, getattr(self, n))


class TestnetLiveSession:
    __test__ = False                                  # not a pytest class

    def __init__(self, clock: Clock, registry: InstrumentRegistry, agg: MultiVenueAggregator, store: OmsStore, *,
                 mode: str, symbol: str = "BTC", limits: SessionLimits | None = None,
                 adapters: Mapping[VenueId, Any] | None = None,
                 fill_sources: Mapping[VenueId, FillSource] | None = None,
                 dms: DeadManSwitchManager | None = None,
                 evaluator: EvaluatorConfig | None = None, risk_limits: RiskLimits | None = None,
                 loop_cfg: DecisionLoopConfig | None = None,
                 peg_fn: Callable[[], StablecoinPegState | None] | None = None,
                 risk: RiskEngine | None = None, maker_timeout_ms: int | None = None, close_mode: str = "dual_taker",
                 hedge_max_slippage_bps: Decimal | None = None,
                 maker_cancel_drift_bps: Decimal | None = None,
                 maker_min_keep_net_bps: Decimal | None = None,
                 max_attempts: int | None = None) -> None:
        if mode not in ("shadow", "live"):
            raise LiveConfigError("mode must be 'shadow' or 'live'")
        self.clock, self.registry, self.agg, self.mode, self.symbol = clock, registry, agg, mode, symbol.upper()
        self.lim = limits or SessionLimits()
        self.venues = (VenueId.ARCUS, VenueId.LIGHTER)
        raw = dict(adapters or {})
        if mode == "shadow":
            self.adapters: dict[VenueId, Any] = {
                v: (a if isinstance(a, ShadowExecution) else ShadowExecution(v, a)) for v, a in raw.items()}
            self.gateway: ShadowGateway | LiveGateway = ShadowGateway(clock)
        else:
            missing = [v.value for v in self.venues if v not in raw]
            if missing:
                raise LiveConfigError(f"live mode needs execution adapters for {missing}")
            if dms is None:
                raise LiveConfigError("live mode needs an armed dead man's switch manager")
            self.adapters = raw
            self.gateway = LiveGateway(clock, raw)
        self.fill_sources = dict(fill_sources or {})
        self.dms = dms
        self.risk = risk or RiskEngine(risk_limits or RiskLimits(), registry)
        if dms is not None and dms.risk is not self.risk:
            dms.risk = self.risk
        lc = loop_cfg or DecisionLoopConfig()
        if lc.q_usd != self.lim.q_usd:
            lc = DecisionLoopConfig(**{**lc.__dict__, "q_usd": self.lim.q_usd})
        self.loop_cfg = lc
        self.oms = OrderManager(store, clock, self.gateway, OmsConfig(not_found_grace_ms=NOT_FOUND_GRACE_MS, lighter_coi_start=max(0, clock.now_ms())))
        self.co = PairCoordinator(self.oms, self.risk, registry, clock, agg.state,
                                  CoordinatorConfig(taker_limit_slippage_bps=self.lim.slippage_bps,
                                                    emergency_limit_slippage_bps=max(self.lim.slippage_bps,
                                                                                     Decimal(50)),
                                                    close_mode=close_mode,
                                                    # Sprint 6C: optional (None = the CoordinatorConfig default)
                                                    **({} if maker_timeout_ms is None
                                                       else {"maker_timeout_ms": maker_timeout_ms}),
                                                    **({} if hedge_max_slippage_bps is None
                                                       else {"hedge_max_slippage_bps": hedge_max_slippage_bps}),
                                                    **({} if maker_cancel_drift_bps is None
                                                       else {"maker_cancel_drift_bps": maker_cancel_drift_bps}),
                                                    **({} if maker_min_keep_net_bps is None
                                                       else {"maker_min_keep_net_bps": maker_min_keep_net_bps})),
                                  peg_fn=peg_fn)
        self.metrics = ReplayMetrics(source=f"testnet websockets ({mode})", mode=mode, policy=lc.policy)
        self.loop = CappedDecisionLoop(clock, registry, agg, ev_cfg=evaluator or EvaluatorConfig(), risk=self.risk,
                                       oms=self.oms, co=self.co, cfg=lc, metrics=self.metrics,
                                       max_opens=self.lim.max_cycles, symbol=self.symbol, max_attempts=max_attempts)
        self.start_ms = clock.now_ms()
        self.deadline_ms = self.start_ms + self.lim.duration_ms
        self.next_reconcile_ms = self.start_ms
        self._had_open_orders = False
        self.halted: str | None = None
        self.stop_reason: str | None = None
        self.notes: list[str] = []
        self.anomalies: list[str] = []
        self.synthesized: list[dict[str, Any]] = []
        self._applied: set[tuple[str, str]] = set()
        self._synth_orders: set[str] = set()
        self._gap_since: dict[str, int] = {}
        self._xid: dict[str, str] = {}
        self.flatten: FlattenResult | None = None
        self.exit_code: int | None = None
        self.ticks = 0

    # ------------------------------------------------------------------ cycles / stop
    def cycle_counts(self) -> dict[str, int]:
        c = {s.value: 0 for s in GroupStatus}
        for g in self.co.groups.values():
            c[g.status.value] += 1
        c["opens"] = self.loop.opens
        return c

    def all_groups_done(self) -> bool:
        return not any(g.status in ACTIVE or g.status is GroupStatus.OPEN for g in self.co.groups.values()) \
            and not self.oms.open_orders()

    def should_stop(self, stop_requested: bool = False) -> str | None:
        if self.halted:
            return "dms_halt"
        if stop_requested:
            return "signal"
        if self.clock.now_ms() >= self.deadline_ms:
            return "timeout"
        if self.loop.cap_reached and self.all_groups_done():
            return "max_cycles"
        return None

    # ------------------------------------------------------------------ DMS
    async def dms_tick(self) -> None:
        if self.dms is None:
            return
        await self.dms.tick()
        for v in self.dms.adapters:
            st = self.dms.state(v)
            if st.consecutive_failures >= self.lim.dms_halt_failures and not self.halted:
                self.halt(f"{v.value} dead man's switch renewal failed {st.consecutive_failures}x in a row")

    def halt(self, why: str) -> None:
        self.halted = why
        self.notes.append(f"HALT: {why}")
        self.risk.kill_switch.engage(f"halt: {why}")
        self.loop.draining = True
        self.cancel_all("halt")

    def cancel_all(self, reason: str) -> int:
        n = 0
        for o in list(self.oms.open_orders()):
            if o.status is S.RESERVED:
                self.oms.abandon(o.client_order_id, reason)
            elif o.status in (S.ACKED, S.PARTIALLY_FILLED):
                if self.oms.request_cancel(o.client_order_id, reason):
                    n += 1
        return n

    # ------------------------------------------------------------------ reconciliation
    async def _fills(self, venue: VenueId, cache: dict[VenueId, Sequence[FillReport]]) -> Sequence[FillReport]:
        if venue not in cache:
            src = self.fill_sources.get(venue)
            rows: Sequence[FillReport] = ()
            if src is not None:
                try:
                    rows = await src()
                except Exception as exc:  # noqa: BLE001
                    self.notes.append(f"{venue.value} fill feed failed: {type(exc).__name__}: "
                                      f"{redact(str(exc))[:160]}")
            cache[venue] = rows
        return cache[venue]

    def _venue_key(self, o: OrderSnapshot) -> str | None:
        """Key the venue fill feed uses for our order: Lighter client_order_index, Arcus orderId."""
        if o.venue is VenueId.LIGHTER:
            return None if o.client_order_index is None else str(o.client_order_index)
        return self._xid.get(o.client_order_id) or o.exchange_order_id

    async def reconcile(self) -> None:
        if not isinstance(self.gateway, LiveGateway):
            return
        now = self.clock.now_ms()
        for v, ad in self.adapters.items():
            try:
                for ev in await ad.poll_events(now):
                    self.gateway.push(ev)
            except Exception as exc:  # noqa: BLE001
                self.notes.append(f"{v.value} poll_events failed: {type(exc).__name__}")
        cache: dict[VenueId, Sequence[FillReport]] = {}
        for o in list(self.oms.open_orders()):
            if o.status in (S.RESERVED, S.PENDING_RESERVE):
                continue
            ad = self.adapters.get(o.venue)
            if ad is None:
                continue
            try:
                q = await ad.query_order(o.client_order_id)
            except Exception as exc:  # noqa: BLE001
                self.notes.append(f"query {o.client_order_id} failed: {type(exc).__name__}")
                continue
            await self._translate(o, q, cache)

    async def _translate(self, o: OrderSnapshot, q: QueryResult, cache: dict[VenueId, Sequence[FillReport]]) -> None:
        assert isinstance(self.gateway, LiveGateway)
        gw, now, coid = self.gateway, self.clock.now_ms(), o.client_order_id
        vs = q.found
        if vs is None:
            gw.remember(coid, q, covered=True)
            return
        if vs.exchange_order_id:
            self._xid[coid] = vs.exchange_order_id
        venue_filled = min(vs.filled_qty, o.request.qty)
        known = o.filled_qty
        if venue_filled > known and coid not in self._synth_orders:
            key = self._venue_key(o)
            rows = sorted(await self._fills(o.venue, cache), key=lambda f: (f.ts_ms, f.trade_id))
            for f in rows:
                if key is None or f.client_order_id != key or (f.venue.value, f.trade_id) in self._applied:
                    continue
                if known + f.qty > o.request.qty:
                    self.anomalies.append(f"{coid}: fill {f.trade_id} would overfill; ignored")
                    continue
                fill = FillReport(o.venue, f.trade_id, coid, f.qty, f.price, f.fee_usd, f.liquidity, f.ts_ms or now)
                gw.push(ExchangeEvent(EventKind.FILL, o.venue, coid, now, fill=fill))
                self._applied.add((f.venue.value, f.trade_id))
                known += f.qty
        if venue_filled > known:
            first = self._gap_since.setdefault(coid, now)
            if now - first >= self.lim.terminal_poll_ms:
                qty = venue_filled - known
                used_avg = vs.avg_fill_price is not None and vs.avg_fill_price > ZERO
                synth_px = vs.avg_fill_price if used_avg else o.request.price
                px_src = "venue avg_fill_price" if used_avg else "protective limit"
                fill = FillReport(o.venue, f"synth:{coid}:{venue_filled}", coid, qty, synth_px, ZERO,
                                  "taker", now)
                gw.push(ExchangeEvent(EventKind.FILL, o.venue, coid, now, fill=fill))
                self._synth_orders.add(coid)
                self.synthesized.append({"client_order_id": coid, "venue": o.venue.value, "qty": dstr(qty),
                                         "price": dstr(synth_px), "fee_usd": "0",
                                         "why": f"venue filled {venue_filled} but fill feed covered {known} after "
                                                f"{self.lim.terminal_poll_ms} ms; price = {px_src}"})
                known += qty
        else:
            self._gap_since.pop(coid, None)
        covered = known >= venue_filled
        if vs.status in (S.ACKED, S.PARTIALLY_FILLED) and o.status in (S.SUBMITTING, S.UNKNOWN_RECONCILING):
            gw.push(ExchangeEvent(EventKind.ACK, o.venue, coid, now, exchange_order_id=vs.exchange_order_id))
        if vs.status in TERMINAL and covered:
            if vs.status is S.CANCELED or (vs.status is S.REJECTED and known > ZERO):
                gw.push(ExchangeEvent(EventKind.CANCELED, o.venue, coid, now, reason=vs.reason or "canceled"))
            elif vs.status is S.EXPIRED:
                kind = EventKind.EXPIRED if known == ZERO else EventKind.CANCELED
                gw.push(ExchangeEvent(kind, o.venue, coid, now, reason=vs.reason or "expired"))
            elif vs.status is S.REJECTED:
                gw.push(ExchangeEvent(EventKind.REJECT, o.venue, coid, now, reason=vs.reason or "rejected"))
        gw.remember(coid, q, covered=covered)

    # ------------------------------------------------------------------ ticks
    def _oms_tick(self) -> None:
        self.oms.pump()
        self.oms.check_timeouts()
        for o in list(self.oms.open_orders()):
            if o.status is S.UNKNOWN_RECONCILING:
                self.oms.reconcile(o.client_order_id)
        self.oms.pump()

    async def _maybe_reconcile(self, force: bool = False) -> None:
        now = self.clock.now_ms()
        has_open = bool(self.oms.open_orders())
        opened_now = has_open and not self._had_open_orders
        self._had_open_orders = has_open
        interval = min(self.lim.reconcile_ms, max(self.lim.step_ms, 300)) if has_open else self.lim.reconcile_ms
        if opened_now:
            self.next_reconcile_ms = now
        elif has_open and self.next_reconcile_ms > now + interval:
            self.next_reconcile_ms = now + interval
        if force or now >= self.next_reconcile_ms:
            self.next_reconcile_ms = now + interval
            await self.reconcile()

    async def tick(self) -> None:
        """One engine iteration: fast-path queued WS events, DMS, reconciliation, decision / coordinator step."""
        self.ticks += 1
        if self.gateway.has_events():
            if self.halted:
                self._oms_tick()
            else:
                self.loop.step()
            await self.gateway.flush(timeout_ms=50, preempt_on_event=True)
        await self.dms_tick()
        await self.gateway.flush(timeout_ms=0)
        await self._maybe_reconcile()
        if self.halted:
            self._oms_tick()
        else:
            self.loop.step()
        await self.gateway.flush(timeout_ms=50, preempt_on_event=True)

    async def shutdown_tick(self) -> None:
        self.ticks += 1
        await self.dms_tick()
        await self.gateway.flush()
        await self._maybe_reconcile()
        self._oms_tick()
        await self.gateway.flush()

    async def run(self, stop: asyncio.Event, sleep: Callable[[int], Awaitable[None]]) -> str:
        """Main loop until a stop condition, then the shutdown sequence. Returns the stop reason."""
        if self.mode == "live":
            assert self.dms is not None
            await self.dms.tick()
            unarmed = [v.value for v in self.dms.adapters if self.dms.deadline(v) is None]
            if unarmed:
                self.halt(f"dead man's switch could not be armed on {unarmed}; no order was sent")
        elif self.dms is not None:
            await self.dms_tick()
        reason = self.should_stop(stop.is_set())
        try:
            while reason is None:
                await self.tick()
                reason = self.should_stop(stop.is_set())
                if reason is None:
                    await sleep(self.lim.step_ms)
        except Exception as exc:
            self.halt(f"unhandled {type(exc).__name__}: {exc}")
            reason = f"exception:{type(exc).__name__}"
        finally:
            self.stop_reason = reason or "exception"
            await self.shutdown(sleep)
        return self.stop_reason

    # ------------------------------------------------------------------ shutdown
    async def _wait_terminal(self, sleep: Callable[[int], Awaitable[None]], ids: Sequence[str] | None,
                             timeout_ms: int) -> bool:
        end = self.clock.now_ms() + timeout_ms
        while True:
            open_ids = {o.client_order_id for o in self.oms.open_orders()}
            if not (open_ids if ids is None else open_ids & set(ids)):
                return True
            if self.clock.now_ms() >= end:
                return False
            await sleep(self.lim.step_ms)
            await self.shutdown_tick()

    async def venue_positions(self) -> dict[VenueId, Decimal] | None:
        """Signed venue position of our symbol per venue (live), None when a venue read failed."""
        out: dict[VenueId, Decimal] = {}
        for v in self.venues:
            lst = self.registry.listing(v, self.symbol)
            if lst is None:
                continue
            try:
                rows = await self.adapters[v].query_positions()
            except Exception as exc:  # noqa: BLE001
                self.notes.append(f"{v.value} query_positions failed: {type(exc).__name__}")
                return None
            native = lst.native_symbol.upper()
            out[v] = sum((p.qty for p in rows if str(p.native_symbol).upper() in (native, self.symbol)
                          or str(p.native_symbol).upper().startswith(self.symbol + "-")), ZERO)
        return out

    def _flatten_order(self, v: VenueId, pos: Decimal, rnd: int) -> tuple[OrderSnapshot | None, str]:
        lst = self.registry.listing(v, self.symbol)
        assert lst is not None
        qty = floor_to_step(abs(pos), lst.lot_size)
        if qty <= ZERO:
            return None, f"{v.value} residual {pos} is below one lot {lst.lot_size} (cannot flatten)"
        side = Side.SELL if pos > ZERO else Side.BUY
        state = self.agg.state()
        book = state.book(v, self.symbol)
        touch = None if book is None else (book.best_ask if side is Side.BUY else book.best_bid)
        if touch is None:
            return None, f"{v.value}: no testnet book touch for the flatten price"
        price = protective_ioc_price(touch, lst.tick_size, side, bps=self.lim.slippage_bps)
        now = self.clock.now_ms()
        dec = self.risk.evaluate_risk_reducing(f"shutdown:{v.value}:{now}:{rnd}", venue=v, symbol=self.symbol,
                                               exposure_before=pos, delta=Decimal(side.sign) * qty,
                                               aggregator_state=state)
        if not dec.approved:
            return None, f"{v.value}: flatten refused by risk ({','.join(dec.reject_reasons)})"
        expiry = lighter_order_expiry(TimeInForce.IOC, now) if v is VenueId.LIGHTER \
            else now + ARCUS_MIN_GTT_AHEAD_MS + 5 * 86_400_000
        req = OrderRequest(intent_id=dec.intent_id, group_id="shutdown-flatten", role=LegRole.EMERGENCY, leg=rnd,
                           attempt=rnd, venue=v, canonical_symbol=self.symbol, native_symbol=lst.native_symbol,
                           side=side, qty=qty, price=price, order_type=OrderType.LIMIT, tif=TimeInForce.IOC,
                           risk_ref=dec.intent_id, reduce_only=True, expiry_ms=expiry)
        res = self.oms.reserve(req, dec)
        if not res.ok or res.order is None:
            return None, f"{v.value}: flatten reserve failed ({res.reason})"
        if not self.oms.submit(res.order.client_order_id):
            self.oms.abandon(res.order.client_order_id, "submit not durable")
            return None, f"{v.value}: flatten submit not durable"
        return self.oms.get(res.order.client_order_id), f"{v.value}: reduce-only IOC {side.value} {qty} @ {price}"

    async def shutdown(self, sleep: Callable[[int], Awaitable[None]]) -> FlattenResult:
        # 1) stop opens
        self.risk.kill_switch.engage(f"shutdown: {self.stop_reason}")
        self.loop.draining = True
        # 2) cancel every open order and wait (bounded) for terminal answers
        await self.gateway.flush()
        self._oms_tick()
        self.cancel_all("shutdown")
        await self.gateway.flush()
        if not await self._wait_terminal(sleep, None, self.lim.drain_timeout_ms):
            self.notes.append(f"open orders still working after {self.lim.drain_timeout_ms} ms: "
                              f"{[o.client_order_id for o in self.oms.open_orders()]}")
            self.cancel_all("shutdown retry")
            await self.gateway.flush()
        # 3) flatten residual positions, verify zero
        fr = FlattenResult(attempted=False, ok=False)
        if self.mode == "shadow":
            net = {v.value: self.oms.positions.qty(v, self.symbol) for v in self.venues}
            fr.before = {k: _q(q) for k, q in net.items()}
            fr.after = dict(fr.before)
            fr.ok = all(q == ZERO for q in net.values())
            fr.notes.append("shadow: no venue position can exist (zero submissions); verified from OMS fills")
        else:
            fr.attempted = True
            pos = await self.venue_positions()
            if pos is None:
                fr.notes.append("could not read venue positions")
            else:
                fr.before = {v.value: _q(q) for v, q in pos.items()}
                for rnd in range(2):
                    residual = {v: q for v, q in pos.items() if q != ZERO}
                    if not residual:
                        break
                    ids = []
                    for v, q in residual.items():
                        o, why = self._flatten_order(v, q, rnd)
                        fr.notes.append(why)
                        if o is not None:
                            ids.append(o.client_order_id)
                            fr.orders.append(o.client_order_id)
                    await self.gateway.flush()
                    await self._wait_terminal(sleep, ids, self.lim.terminal_poll_ms + self.lim.reconcile_ms)
                    pos = await self._positions_settled(sleep)
                    if pos is None:
                        break
                if pos is not None:
                    fr.after = {v.value: _q(q) for v, q in pos.items()}
                    fr.ok = all(q == ZERO for q in pos.values())
        self.flatten = fr
        if not fr.ok:
            self.notes.append("FLATTEN VERIFICATION FAILED: residual venue position is not zero — act manually")
        # 4) disarm the dead man's switch
        if self.dms is not None:
            await self.dms.disarm_all()
        self.exit_code = EXIT_FLATTEN_FAILED if not fr.ok else (EXIT_HALTED if self.halted else EXIT_OK)
        return fr

    async def _positions_settled(self, sleep: Callable[[int], Awaitable[None]]) -> dict[VenueId, Decimal] | None:
        """Re-read venue positions until zero or ``terminal_poll_ms`` (positions can lag the fills)."""
        end = self.clock.now_ms() + self.lim.terminal_poll_ms
        while True:
            pos = await self.venue_positions()
            if pos is None or all(q == ZERO for q in pos.values()) or self.clock.now_ms() >= end:
                return pos
            await sleep(self.lim.reconcile_ms)
            await self.shutdown_tick()

    # ------------------------------------------------------------------ report
    def order_rows(self) -> list[dict[str, Any]]:
        rows = []
        for o in self.oms.orders():
            r = intended_row(o, o.created_ms)
            r.update({"status": o.status.value, "filled_qty": dstr(o.filled_qty),
                      "avg_fill_price": dstr(o.avg_fill_price), "fees_usd": dstr(o.fees_usd), "reason": o.reason,
                      "exchange_order_id": o.exchange_order_id, "synthesized_fill": o.client_order_id in
                      self._synth_orders})
            rows.append(r)
        return rows

    def report(self, *, notes: Sequence[str] = (), extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
        gw = self.gateway
        submitted = len(gw.submits) if isinstance(gw, LiveGateway) else 0
        groups = []
        for g in self.co.groups.values():
            gross, fees = self.co.group_pnl_breakdown(g)
            groups.append({"group_id": g.group_id, "status": g.status.value, "flow": g.flow.value,
                           "target_qty": dstr(g.target_qty), "gross_usd": dstr(gross), "fees_usd": dstr(fees),
                           "net_usd": dstr(gross - fees), "notes": g.notes[-10:]})
        dms_events = [] if self.dms is None else [
            {"ts_ms": e.ts_ms, "venue": e.venue.value, "kind": e.kind.value, "level": e.level, "detail": e.detail}
            for e in self.dms.events]
        fr = self.flatten
        rep: dict[str, Any] = {
            "disclaimer": LIVE_TESTNET_DISCLAIMER, "mode": self.mode, "symbol": self.symbol,
            "limits": {"q_usd": dstr(self.lim.q_usd), "max_cycles": self.lim.max_cycles,
                       "duration_s": self.lim.duration_ms // 1000, "slippage_bps": dstr(self.lim.slippage_bps),
                       "reconcile_ms": self.lim.reconcile_ms, "terminal_poll_ms": self.lim.terminal_poll_ms,
                       "dms_halt_failures": self.lim.dms_halt_failures},
            "start_ms": self.start_ms, "end_ms": self.clock.now_ms(), "ticks": self.ticks,
            "stop_reason": self.stop_reason, "halted": self.halted, "exit_code": self.exit_code,
            "cycles": self.cycle_counts(),
            "venue_orders_submitted": submitted,
            "intended_orders": list(gw.intended) if isinstance(gw, ShadowGateway) else list(gw.submits),
            "shadow_refused_calls": {v.value: a.refused for v, a in self.adapters.items()
                                     if isinstance(a, ShadowExecution)},
            "gateway_errors": list(gw.errors) if isinstance(gw, LiveGateway) else [],
            "decisions": [e.__dict__ for e in self.loop.events if e.action != "evaluate"],
            "decision_ticks": sum(1 for e in self.loop.events if e.action == "evaluate"),
            "groups": groups, "dms_events": dms_events,
            "flatten": None if fr is None else {"attempted": fr.attempted, "ok": fr.ok, "before": fr.before,
                                                "after": fr.after, "orders": fr.orders, "notes": fr.notes},
            "synthesized_fills": list(self.synthesized),
            "oms_anomalies": list(self.oms.anomalies) + list(self.anomalies),
            "kill_switch": self.risk.kill_switch.reason if self.risk.kill_switch.engaged else None,
            "notes": list(notes) + list(self.notes),
        }
        if extra:
            rep.update(extra)
        return rep


def to_markdown(r: Mapping[str, Any]) -> str:
    fl = r.get("flatten") or {}
    lines = [f"# Testnet live runner report ({r['mode']})", "", f"> {r['disclaimer']}", "",
             f"- stop_reason: **{r['stop_reason']}**  exit_code: **{r['exit_code']}**  halted: {r['halted']}",
             f"- limits: `{r['limits']}`",
             f"- cycles: `{r['cycles']}`",
             f"- venue orders submitted: **{r['venue_orders_submitted']}**  intended orders: "
             f"{len(r['intended_orders'])}",
             f"- flatten ok: **{fl.get('ok')}**  before: `{fl.get('before')}`  after: `{fl.get('after')}`",
             f"- synthesized fills: {len(r['synthesized_fills'])}  OMS anomalies: {len(r['oms_anomalies'])}",
             f"- DMS events: {len(r['dms_events'])}  kill switch: {r['kill_switch']}", ""]
    if fl and not fl.get("ok"):
        lines += ["## !!! FLATTEN VERIFICATION FAILED — residual testnet position, act manually !!!", ""]
    lines += ["## Groups", ""] + [f"- {g['group_id']}: {g['status']} net={g['net_usd']} fees={g['fees_usd']}"
                                  for g in r["groups"]]
    lines += ["", "## Notes", ""] + [f"- {n}" for n in r["notes"]] + [""]
    return "\n".join(lines)


__all__ = ["DURATION_S_DEFAULT", "EXIT_FLATTEN_FAILED", "EXIT_HALTED", "EXIT_OK", "LIGHTER_RH_TESTNET_BTC_MARKET_ID",
           "LIGHTER_RH_TESTNET_CHAIN_ID", "LIVE_TESTNET_DISCLAIMER", "MAX_CYCLES_DEFAULT", "NOT_FOUND_GRACE_MS",
           "Q_USD_DEFAULT", "Q_USD_MAX", "SHADOW_REASON", "SLIPPAGE_BPS_DEFAULT", "SLIPPAGE_BPS_MAX",
           "TERMINAL_POLL_MS", "CappedDecisionLoop", "FlattenResult", "LiveConfigError", "LiveGateway",
           "SessionLimits", "ShadowExecution", "ShadowGateway", "ShadowSubmitRefused", "TestnetLiveSession",
           "check_mode_flags", "check_positive_int", "check_q_usd", "check_registry_testnet",
           "check_slippage_bps", "check_testnet_urls", "intended_row", "to_markdown"]
