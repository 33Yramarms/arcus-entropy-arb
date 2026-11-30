"""Live-book paper trading session (Sprint 5A) — PURE engine: no network, no file I/O, no clock reads.

    live WS frames (live_transport, read-only) -> MultiVenueAggregator (real ms L2 books)
        -> evaluate_all (Evaluator) -> RiskEngine -> PairCoordinator -> OrderManager (write-ahead store)
        -> PaperExchange (matches against the CURRENT live aggregator book: no synthetic ladder)

The script ``scripts/run_live_paper.py`` owns the sockets, the clock (SystemClock), the SQLite store and the files;
tests drive the same :class:`LivePaperSession` with a FakeClock and recorded / scripted frames.

Everything this produces is SIMULATED ("LIVE-BOOK PAPER"): the books are real, the fills are not. The paper engine
has no queue position model (a resting maker order fills as soon as the opposite touch trades through its price,
bounded by the visible size at / through it, once per new book content) and our own fills do not deplete the live
book. ``theoretical_*`` numbers are evaluator outputs at decision time; ``simulated_*`` numbers come from paper fills.
Neither is real or expected profit.

Live-book statistics added on top of the Sprint 4B report:
* ``partial_fill_rate`` — orders with 0 < filled < qty / orders with any fill;
* ``maker_timeout_cancel_rate`` — maker (post-only PRIMARY) orders whose cancel was requested with reason
  ``"maker timeout"`` / all maker primaries; ``maker_fill_rate`` — maker primaries with any fill / all;
* ``lighter_cancel_race`` — on Lighter: cancels that executed after the order was already done (lost the race to a
  fill / expiry) and maker fills that landed inside the cancel window (cancel sent, not executed yet: latency +
  cancel speed bump, Standard 300 ms / Premium 0 ms).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Mapping

from trader_core.aggregator import MultiVenueAggregator
from trader_core.clock import Clock
from trader_core.coordinator import ACTIVE, CoordinatorConfig, GroupStatus, PairCoordinator
from trader_core.dec import BPS, ZERO, dstr
from trader_core.evaluator import BasisTracker, EvaluatorConfig, evaluate_all
from trader_core.models import OpportunityStatus, Pair, VenueId
from trader_core.oms import (LegRole, OmsConfig, OmsStore, OrderManager, OrderStatus, OrderUpdate, TimeInForce)
from trader_core.paper_exchange import PaperExchange, default_rules
from trader_core.registry import InstrumentRegistry
from trader_core.replay import ReplayMetrics
from trader_core.risk import RiskEngine, RiskLimits, StablecoinPegState

LIVE_DISCLAIMER = ("LIVE-BOOK PAPER / SIMULATED RESULT — real-time public L2 books from the venues' read-only "
                   "websockets, but every fill comes from the deterministic paper matching engine; no order was sent "
                   "to any venue. 'theoretical_*' = evaluator numbers at decision time; 'simulated_*' = paper fills. "
                   "Neither is real or expected profit.")
MAKER_TIMEOUT_REASON = "maker timeout"


@dataclass(frozen=True)
class LivePaperConfig:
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

    def __post_init__(self) -> None:
        if self.policy not in ("low-wear", "arbitrage"):
            raise ValueError("policy must be 'low-wear' or 'arbitrage'")
        if not isinstance(self.q_usd, Decimal) or self.q_usd <= ZERO:
            raise ValueError("q_usd must be a positive Decimal")


@dataclass
class LiveStats:
    maker_primaries: int = 0
    maker_filled: int = 0
    maker_timeout_cancels: int = 0
    cancel_reasons: dict[str, str] = field(default_factory=dict)


class LivePaperSession:
    def __init__(self, clock: Clock, registry: InstrumentRegistry, agg: MultiVenueAggregator, store: OmsStore, *,
                 evaluator: EvaluatorConfig, limits: RiskLimits, config: LivePaperConfig,
                 latency_ms: Mapping[VenueId, int] | None = None,
                 peg_fn: Callable[[], StablecoinPegState | None] | None = None,
                 coordinator: CoordinatorConfig | None = None, oms: OmsConfig | None = None,
                 risk: RiskEngine | None = None) -> None:
        self.clock, self.registry, self.agg, self.cfg, self.ev_cfg = clock, registry, agg, config, evaluator
        self.exchange = PaperExchange(clock, registry, agg.book,
                                      default_rules(registry, dict(latency_ms) if latency_ms else None))
        self.risk = risk or RiskEngine(limits, registry)
        self.oms = OrderManager(store, clock, self.exchange, oms or OmsConfig())
        self.co = PairCoordinator(self.oms, self.risk, registry, clock, agg.state, coordinator or CoordinatorConfig(),
                                  peg_fn=peg_fn)
        self.basis = BasisTracker(window_ms=config.basis_window_ms, min_samples=config.basis_min_samples)
        self.start_ms = clock.now_ms()
        self.next_decision_ms = self.start_ms + config.warmup_ms
        self.last_open_ms = -10 ** 18
        self.opened_at: dict[str, int] = {}
        self.draining = False
        self.m = ReplayMetrics(source="live websockets (read-only)", mode="", policy=config.policy)
        self.live = LiveStats()
        self.oms.listeners.append(self._on_update)

    # ------------------------------------------------------------------ hooks
    def _on_update(self, upd: OrderUpdate) -> None:
        o = upd.order
        if o.status is OrderStatus.CANCELING and o.client_order_id not in self.live.cancel_reasons:
            self.live.cancel_reasons[o.client_order_id] = o.reason

    def _pair_allowed(self, pair: Pair) -> bool:
        return self.cfg.pairs is None or pair in self.cfg.pairs

    # ------------------------------------------------------------------ main step
    def step(self) -> None:
        """One engine iteration at ``clock.now_ms()``: venue events, group driving, decisions on cadence."""
        now = self.clock.now_ms()
        self.co.step()
        st = self.agg.state()
        marks = self.co.marks(st)
        expo = ZERO
        for s in self.oms.positions.symbols():
            ms = [marks[(v, s)] for v in VenueId if (v, s) in marks]
            if ms:
                expo += abs(self.oms.positions.net_base(s) * (sum(ms) / len(ms)))
        self.m.peak_net_exposure_usd = max(self.m.peak_net_exposure_usd, expo)
        if self.draining or now < self.next_decision_ms:
            return
        self.next_decision_ms = now + self.cfg.decide_ms
        for s in self.registry.symbols():
            prices = {v: st.oracle[(v, s)] for v in VenueId if (v, s) in st.oracle}
            if len(prices) >= 2:
                self.registry.update_oracle_prices(s, prices, now)
        res = evaluate_all(st, self.registry, [self.cfg.q_usd], self.basis.snapshot(now), self.ev_cfg)
        self.basis.observe(st, self.registry, self.cfg.q_usd)
        self.m.decisions += 1
        for gid, t0 in list(self.opened_at.items()):
            if now - t0 >= self.cfg.hold_ms and self.co.groups[gid].status is GroupStatus.OPEN:
                self.co.close(gid)
                self.opened_at.pop(gid)
        busy = {g.symbol for g in self.co.groups.values() if g.status in ACTIVE or g.status is GroupStatus.OPEN}
        cand = None
        if self.cfg.policy == "arbitrage":
            for o in res.arbitrage:
                if o.status is OpportunityStatus.OK and self._pair_allowed(o.pair) \
                        and (o.risk_adjusted_net_bps or ZERO) > self.cfg.min_net_bps and o.canonical_symbol not in busy:
                    cand = o
                    break
        elif now - self.last_open_ms >= self.cfg.every_ms:
            for o in res.low_wear_hedge:
                if o.status in (OpportunityStatus.OK, OpportunityStatus.BASIS_WARMUP) and o.net_bps is not None \
                        and self._pair_allowed(o.pair) and o.canonical_symbol not in busy:
                    cand = o
                    break
        if cand is None:
            return
        r = self.co.open(cand)
        self.last_open_ms = now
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

    def begin_drain(self) -> None:
        """Stop opening; close every OPEN group (risk-reducing closes)."""
        self.draining = True
        for gid in list(self.opened_at):
            if self.co.groups[gid].status is GroupStatus.OPEN:
                self.co.close(gid)
        for g in self.co.groups.values():
            if g.status is GroupStatus.OPEN:
                self.co.close(g.group_id)

    def drained(self) -> bool:
        return not any(g.status in ACTIVE for g in self.co.groups.values()) and not self.oms.open_orders()

    def next_wake_ms(self, step_ms: int) -> int:
        now = self.clock.now_ms()
        e = self.exchange.next_event_ms()
        return max(now + 1, min(now + step_ms, e if e is not None and e > now else now + step_ms))

    # ------------------------------------------------------------------ report
    def finalize(self, *, mode: str, notes: list[str], extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
        m = self.m
        m.mode = mode
        m.duration_ms = self.clock.now_ms() - self.start_ms
        m.notes = list(notes)
        marks = self.co.marks()
        m.fills = len(self.exchange.all_fills)
        live = self.live
        for o in self.oms.orders():
            m.orders += 1
            rq = o.request
            if o.filled_qty > ZERO:
                m.filled_orders += 1
                if o.filled_qty < rq.qty:
                    m.partial_orders += 1
                m.traded_notional_usd += o.filled_notional
                m.total_explicit_fees_usd += o.fees_usd
                exp = self.co.expected_px.get(o.client_order_id)
                if exp is not None:
                    m.simulated_slippage_usd += Decimal(rq.side.sign) * (o.filled_notional - exp * o.filled_qty)
            if o.status is OrderStatus.REJECTED:
                m.rejected_orders += 1
            if rq.role is LegRole.PRIMARY and rq.tif is TimeInForce.POST_ONLY:
                live.maker_primaries += 1
                live.maker_filled += o.filled_qty > ZERO
                live.maker_timeout_cancels += live.cancel_reasons.get(o.client_order_id) == MAKER_TIMEOUT_REASON
        m.simulated_realized_pnl_usd = self.oms.positions.realized_pnl_usd - self.oms.positions.fees_usd
        m.simulated_unrealized_pnl_usd = self.oms.positions.unrealized_pnl_usd(marks)
        for g in self.co.groups.values():
            m.groups += 1
            m.group_status[g.status.value] = m.group_status.get(g.status.value, 0) + 1
            if g.status is GroupStatus.CLOSED:
                legs = [o for o in self.oms.orders_for_group(g.group_id) if o.request.role is not LegRole.CLOSE]
                m.round_trips += 1
                m.round_trip_entry_notional_usd += sum((o.filled_notional for o in legs), ZERO) / 2
                m.round_trip_net_pnl_usd += self.co.group_realized_pnl(g)
        m.hedge_failures = self.co.hedge_failures
        m.kill_switch = self.risk.kill_switch.reason if self.risk.kill_switch.engaged else ""
        if sum(m.reject_codes.values()) and not m.intents_approved:
            m.notes.append("no intent approved — see reject_codes")
        rep = m.as_dict()
        rep["disclaimer"] = LIVE_DISCLAIMER
        rep["label"] = "LIVE-BOOK PAPER / SIMULATED"

        def rate(n: int, d: int) -> str | None:
            return None if d == 0 else format((Decimal(n) / Decimal(d)).quantize(Decimal("0.0001")), "f")
        ex = self.exchange
        L = VenueId.LIGHTER
        rep["live_book_stats"] = {
            "partial_fill_rate": rep["partial_fill_rate"],
            "maker_primary_orders": live.maker_primaries,
            "maker_primary_filled": live.maker_filled,
            "maker_fill_rate": rate(live.maker_filled, live.maker_primaries),
            "maker_timeout_cancels": live.maker_timeout_cancels,
            "maker_timeout_cancel_rate": rate(live.maker_timeout_cancels, live.maker_primaries),
            "lighter_cancel_race_lost": ex.cancel_race_lost_by_venue[L],
            "lighter_fills_in_cancel_window": ex.fills_in_cancel_window_by_venue[L],
            "lighter_cancel_race_total": ex.cancel_race_lost_by_venue[L] + ex.fills_in_cancel_window_by_venue[L],
            "cancel_race_lost_by_venue": {v.value: n for v, n in ex.cancel_race_lost_by_venue.items()},
            "fills_in_cancel_window_by_venue": {v.value: n for v, n in ex.fills_in_cancel_window_by_venue.items()},
        }
        rep["paper_exchange"] = {"received": {v.value: n for v, n in ex.received.items()},
                                 "accepted": {v.value: n for v, n in ex.accepted.items()},
                                 "rejections": [f"{v.value}: {why}" for v, _, why in ex.rejections][:20],
                                 "cancels_lost_race": ex.cancels_lost_race, "queries": ex.queries}
        rep["risk"] = {"blocked_venues": {v.value: r for v, r in self.risk.blocked_venues.items()},
                       "net_loss_streak": self.risk.consecutive_losses,
                       "round_trips_net_usd": [format(r.net_pnl_usd.quantize(Decimal("0.0001")), "f")
                                               for r in self.risk.round_trips]}
        if m.traded_notional_usd > ZERO:
            rep["simulated_fees_bps_of_traded"] = format(
                (m.total_explicit_fees_usd / m.traded_notional_usd * BPS).quantize(Decimal("0.0001")), "f")
        if extra:
            rep.update(extra)
        return rep

    def order_rows(self) -> list[dict[str, Any]]:
        out = []
        for o in self.oms.orders():
            rq = o.request
            out.append({"coid": o.client_order_id, "group": rq.group_id, "role": rq.role.value,
                        "venue": rq.venue.value, "side": rq.side.value, "tif": rq.tif.value, "qty": str(rq.qty),
                        "limit": str(rq.price), "filled": str(o.filled_qty),
                        "avg_px": dstr(o.avg_fill_price) if o.avg_fill_price is not None else None,
                        "expected_px": dstr(self.co.expected_px[o.client_order_id])
                        if o.client_order_id in self.co.expected_px else None,
                        "fees_usd": str(o.fees_usd), "status": o.status.value, "reason": o.reason,
                        "cancel_reason": self.live.cancel_reasons.get(o.client_order_id),
                        "t_created_ms": o.created_ms - self.start_ms, "t_updated_ms": o.updated_ms - self.start_ms})
        return out

    def event_rows(self) -> list[dict[str, Any]]:
        return [{"t_ms": ts - self.start_ms, "group": gid, "kind": kind, "detail": detail}
                for ts, gid, kind, detail in self.co.events]


def to_markdown(r: Mapping[str, Any]) -> str:
    """Report in the Sprint 4B layout, labelled LIVE-BOOK PAPER / SIMULATED."""
    L = ["# Live-book paper report (LIVE-BOOK PAPER / SIMULATED)", "", f"> {r['disclaimer']}", "",
         f"- source: `{r['source']}`  policy: **{r['policy']}**  modes: {r['mode']}  duration: {r['duration_s']} s",
         f"- decisions {r['decisions']}, intents approved {r['intents']['approved']} / rejected "
         f"{r['intents']['rejected']} {r['intents']['reject_codes']}",
         f"- groups {r['groups']}", "", "| metric | value |", "|---|---|"]
    for k in ("orders", "fills", "filled_orders", "partial_fill_orders", "partial_fill_rate", "rejected_orders",
              "peak_dual_net_exposure_usd", "total_explicit_fees_usd", "traded_notional_usd", "simulated_slippage_usd",
              "simulated_slippage_bps", "simulated_round_trips", "simulated_net_wear_bps",
              "simulated_fill_net_pnl_usd", "simulated_realized_pnl_usd", "simulated_unrealized_pnl_usd",
              "theoretical_open_spread_bps_avg", "theoretical_net_bps_avg", "theoretical_round_trip_wear_bps_avg",
              "hedge_failures", "kill_switch"):
        L.append(f"| {k} | {r.get(k)} |")
    L += ["", "## Live-book execution statistics (SIMULATED fills on real books)", "", "| metric | value |", "|---|---|"]
    for k, v in r["live_book_stats"].items():
        L.append(f"| {k} | {v} |")
    if "feeds" in r:
        L += ["", "## Feeds (read-only)", "", "```", _plain(r["feeds"]), "```"]
    L += ["", "Theoretical = evaluator numbers at decision time (visible-depth VWAP, model costs). Simulated = paper fills "
          "(latency, speed bumps, partials) on the live books. Neither is live PnL.", "", "Notes:"]
    L += [f"- {n}" for n in r["notes"]]
    return "\n".join(L) + "\n"


def _plain(x: Any, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(x, Mapping):
        return "\n".join(f"{pad}{k}:" + ("\n" + _plain(v, indent + 1) if isinstance(v, (Mapping, list)) and v
                                       else f" {v}") for k, v in x.items())
    if isinstance(x, list):
        return "\n".join(f"{pad}- {v}" for v in x)
    return f"{pad}{x}"


__all__ = ["LIVE_DISCLAIMER", "MAKER_TIMEOUT_REASON", "LivePaperConfig", "LivePaperSession", "LiveStats", "to_markdown"]
