"""Paper-replay building blocks (PURE: no file / network I/O; the script reads the SQLite and feeds these).

* :class:`ReplayAdapter` — a Sans-I/O :class:`VenueFeedAdapter` for already-reconstructed books, so a replay drives the
  REAL ``MultiVenueAggregator`` (health, staleness, fault isolation) exactly like the live adapters. Frames:
  ``{"type": "replay_book", "symbol": native, "bids": [[px, sz], ...], "asks": [...]}`` (full snapshot),
  ``{"type": "replay_invalidate", "symbol": native}`` (recorded health not HEALTHY -> NOT_READY) and
  ``{"type": "replay_heartbeat"}`` (connection proof: re-publishes every ready book — sample-and-hold between
  recorded samples).
* :func:`ladder_from_summary` — Sprint 4A ``smoke.sqlite`` stores, per (ts, venue, symbol), only best bid / ask,
  total visible depth per side (USD) and the number of levels (``book_snapshot_long``): NO per-level L2. A replay
  therefore reconstructs an L1-ANCHORED SYNTHETIC LADDER: ``levels`` price levels per side spaced one tick apart
  from the recorded touch, the recorded depth × ``depth_haircut`` split evenly across them (floored to the lot).
  This is an approximation of the real ladder shape (documented in every report).
* :func:`synthetic_series` — deterministic synthetic L2 (integer-tick random walk, seeded) for offline runs.
* :class:`ReplayMetrics` — the structured paper report; every money number is SIMULATED and labelled so.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from typing import Any, Iterable, Mapping

from trader_core.adapters.base import FeedResult, KeepAlivePolicy, LocalBook, VenueFeedAdapter
from trader_core.dec import BPS, D, TWO, ZERO
from trader_core.models import VenueId

DISCLAIMER = ("PAPER / SIMULATED RESULT — fills come from a deterministic paper matching engine against replayed or "
              "synthetic visible depth; no order was sent to any venue. 'theoretical_*' = evaluator numbers at "
              "decision time; 'simulated_*' = paper fills. Neither is real or expected profit.")


class ReplayAdapter(VenueFeedAdapter):
    keepalive = KeepAlivePolicy(native_ping_interval_s=None, json_ping_interval_ms=None, json_ping_message=None,
                                watchdog_ms=15_000, note="replay: heartbeat frames from the driver")

    def __init__(self, venue: VenueId, natives: Iterable[str]) -> None:
        super().__init__()
        self.venue = venue
        self._books = {n: LocalBook(venue, n) for n in natives}

    def books(self) -> dict[str, LocalBook]:
        return self._books

    def subscribe_messages(self) -> list[dict[str, Any]]:
        return []

    def _handle(self, msg: dict[str, Any], recv_ms: int) -> FeedResult:
        t = msg.get("type")
        if t == "replay_heartbeat":
            out = []
            for n, b in self._books.items():
                if b.ready:
                    b.confirmed_ms = b.recv_ms = recv_ms
                    out.append(n)
            return FeedResult(updated=tuple(out))
        b = self._books.get(msg.get("symbol", ""))
        if b is None:
            return FeedResult()
        if t == "replay_invalidate":
            b.invalidate()
            return FeedResult(invalidated=(b.native_symbol,))
        if t == "replay_book":
            b.invalidate()
            b.replace([(D(p), D(s)) for p, s in msg["bids"]], [(D(p), D(s)) for p, s in msg["asks"]])
            b.check_not_crossed()
            b.valid, b.provisional = True, False
            b.recv_ms = b.confirmed_ms = recv_ms
            return FeedResult(updated=(b.native_symbol,))
        return FeedResult()


def ladder_from_summary(best_bid: Decimal, best_ask: Decimal, bid_depth_usd: Decimal, ask_depth_usd: Decimal,
                        levels_bid: int, levels_ask: int, tick: Decimal, lot: Decimal,
                        depth_haircut: Decimal = Decimal("0.1"),
                        max_levels: int = 20) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
    if best_bid >= best_ask:
        raise ValueError("crossed summary row")
    out = []
    for best, depth, n, sign in ((best_bid, bid_depth_usd, levels_bid, -1), (best_ask, ask_depth_usd, levels_ask, 1)):
        n = max(1, min(n, max_levels))
        per_level_usd = depth * depth_haircut / Decimal(n)
        side = []
        for i in range(n):
            px = best + Decimal(sign * i) * tick
            if px <= ZERO:
                break
            sz = (per_level_usd / px / lot).to_integral_value(rounding=ROUND_DOWN) * lot
            side.append((px, sz if sz > ZERO else lot))
        out.append(side)
    return out[0], out[1]


@dataclass(frozen=True)
class SummaryRow:
    ts_ms: int
    venue: VenueId
    symbol: str
    metrics: Mapping[str, str | None]

    @property
    def healthy(self) -> bool:
        return self.metrics.get("health") == "HEALTHY" and all(
            self.metrics.get(k) not in (None, "") for k in ("best_bid", "best_ask", "bid_depth_usd", "ask_depth_usd"))


def group_summary_rows(rows: Iterable[tuple[int, str, str, str, str | None]]) -> list[SummaryRow]:
    """``book_snapshot_long`` rows (ts_ms, venue, symbol, metric, value) -> one SummaryRow per (ts, venue, symbol)."""
    acc: dict[tuple[int, str, str], dict[str, str | None]] = {}
    for ts, venue, sym, metric, value in rows:
        acc.setdefault((ts, venue, sym), {})[metric] = value
    return [SummaryRow(ts, VenueId(v), s, m) for (ts, v, s), m in sorted(acc.items())]


def synthetic_series(symbols: Mapping[str, Decimal], venues: Iterable[VenueId], ticks: Mapping[tuple[VenueId, str],
                     Decimal], *, start_ms: int, duration_ms: int, interval_ms: int = 1_000, seed: int = 7,
                     spread_ticks: int = 2, levels: int = 10, level_usd: Decimal = Decimal(20_000),
                     basis_walk_ticks: int = 3) -> list[tuple[int, VenueId, str, list, list]]:
    """Deterministic synthetic L2: a common mid random walk per symbol plus an independent per-venue basis walk
    (integer ticks; ``random.Random(seed)`` integers only — no floats). Returns (ts, venue, symbol, bids, asks)."""
    rng = random.Random(seed)
    vs = list(venues)
    mids = dict(symbols)
    basis = {(v, s): 0 for v in vs for s in symbols}
    out = []
    t = start_ms
    while t < start_ms + duration_ms:
        for s in symbols:
            step = max(ticks[(v, s)] for v in vs)
            mids[s] += step * rng.randint(-2, 2)
            for v in vs:
                basis[(v, s)] = max(-20, min(20, basis[(v, s)] + rng.randint(-basis_walk_ticks, basis_walk_ticks)))
                tick = ticks[(v, s)]
                mid = (mids[s] / tick).to_integral_value() * tick + tick * basis[(v, s)]
                bb, ba = mid - tick * spread_ticks, mid + tick * spread_ticks
                sz = lambda px: (level_usd / px).quantize(Decimal("0.001"), rounding=ROUND_DOWN)  # noqa: E731
                bids = [(bb - tick * i, sz(bb - tick * i)) for i in range(levels)]
                asks = [(ba + tick * i, sz(ba + tick * i)) for i in range(levels)]
                out.append((t, v, s, bids, asks))
        t += interval_ms
    return out


@dataclass
class ReplayMetrics:
    """Structured paper report. ``theoretical_*`` = evaluator at decision time; ``simulated_*`` = paper fills."""
    source: str
    mode: str
    policy: str
    duration_ms: int = 0
    decisions: int = 0
    intents_approved: int = 0
    intents_rejected: int = 0
    reject_codes: dict[str, int] = field(default_factory=dict)
    groups: int = 0
    group_status: dict[str, int] = field(default_factory=dict)
    orders: int = 0
    fills: int = 0
    filled_orders: int = 0
    partial_orders: int = 0
    rejected_orders: int = 0
    peak_net_exposure_usd: Decimal = ZERO
    total_explicit_fees_usd: Decimal = ZERO
    traded_notional_usd: Decimal = ZERO
    simulated_slippage_usd: Decimal = ZERO
    simulated_realized_pnl_usd: Decimal = ZERO
    simulated_unrealized_pnl_usd: Decimal = ZERO
    round_trips: int = 0
    round_trip_entry_notional_usd: Decimal = ZERO
    round_trip_net_pnl_usd: Decimal = ZERO
    theoretical_open_spread_bps_sum: Decimal = ZERO
    theoretical_net_bps_sum: Decimal = ZERO
    theoretical_wear_bps_sum: Decimal = ZERO
    hedge_failures: int = 0
    kill_switch: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def partial_fill_rate(self) -> Decimal:
        return ZERO if self.filled_orders == 0 else Decimal(self.partial_orders) / Decimal(self.filled_orders)

    @property
    def simulated_slippage_bps(self) -> Decimal:
        return ZERO if self.traded_notional_usd == ZERO else self.simulated_slippage_usd / self.traded_notional_usd * BPS

    @property
    def simulated_net_wear_bps(self) -> Decimal | None:
        """Cost of a completed open+close delta-neutral round trip from paper fills: −net PnL / entry notional."""
        if self.round_trip_entry_notional_usd == ZERO:
            return None
        return -self.round_trip_net_pnl_usd / self.round_trip_entry_notional_usd * BPS

    def as_dict(self) -> dict[str, Any]:
        def q(x: Decimal | None, e: str = "0.0001") -> str | None:
            return None if x is None else format(x.quantize(Decimal(e)), "f")
        n = max(self.intents_approved, 1)
        return {
            "disclaimer": DISCLAIMER, "source": self.source, "mode": self.mode, "policy": self.policy,
            "duration_s": self.duration_ms // 1000, "decisions": self.decisions,
            "intents": {"approved": self.intents_approved, "rejected": self.intents_rejected,
                        "reject_codes": dict(sorted(self.reject_codes.items()))},
            "groups": {"total": self.groups, "by_status": dict(sorted(self.group_status.items()))},
            "orders": self.orders, "fills": self.fills, "filled_orders": self.filled_orders,
            "partial_fill_orders": self.partial_orders, "partial_fill_rate": q(self.partial_fill_rate),
            "rejected_orders": self.rejected_orders,
            "peak_dual_net_exposure_usd": q(self.peak_net_exposure_usd, "0.01"),
            "total_explicit_fees_usd": q(self.total_explicit_fees_usd),
            "traded_notional_usd": q(self.traded_notional_usd, "0.01"),
            "simulated_slippage_usd": q(self.simulated_slippage_usd),
            "simulated_slippage_bps": q(self.simulated_slippage_bps),
            "simulated_round_trips": self.round_trips,
            "simulated_net_wear_bps": q(self.simulated_net_wear_bps),
            "simulated_fill_net_pnl_usd": q(self.simulated_realized_pnl_usd + self.simulated_unrealized_pnl_usd),
            "simulated_realized_pnl_usd": q(self.simulated_realized_pnl_usd),          # net of explicit fees
            "simulated_unrealized_pnl_usd": q(self.simulated_unrealized_pnl_usd),
            "theoretical_open_spread_bps_avg": q(self.theoretical_open_spread_bps_sum / n),
            "theoretical_net_bps_avg": q(self.theoretical_net_bps_sum / n),
            "theoretical_round_trip_wear_bps_avg": q(self.theoretical_wear_bps_sum / n),
            "hedge_failures": self.hedge_failures, "kill_switch": self.kill_switch, "notes": self.notes,
        }


def mid(bids: list, asks: list) -> Decimal:
    return (bids[0][0] + asks[0][0]) / TWO


__all__ = ["DISCLAIMER", "ReplayAdapter", "ReplayMetrics", "SummaryRow", "group_summary_rows", "ladder_from_summary",
           "mid", "synthetic_series"]
