"""Phase 17 offline multi-asset paper engine. No network, no credentials, no orders.

Every result is ``mode=PAPER`` and ``is_simulated=true``. Fills come from the episode
plan, never from an exchange. Margin is reserved through :class:`CapitalPool` and is
released only after the position is flat. A failed reserve leaves both pools unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from trader_core.capital_allocator import (
    VENUES, AllocationRejection, AllocationTicket, CapitalConfig, CapitalPool, candidates_from_phase15,
)
from trader_core.dec import ZERO, dstr
from trader_core.opportunity_ranker import ACTIONABLE

PAPER = "PAPER"
FULL_HEDGE = "FULL_HEDGE"
PARTIAL_FILL = "PARTIAL_FILL"
ONE_LEG_FILL = "ONE_LEG_FILL"
STALE_BOOK = "STALE_BOOK"
DIRTY_BOOK = "DIRTY_BOOK"
CAPITAL_CONFLICT = "CAPITAL_CONFLICT"
NOT_ACTIONABLE = "NOT_ACTIONABLE"
OK_BOOK = "OK"
_BPS = Decimal(10000)

POLICY = (
    "Paper fills are planned inputs. This module does not call an exchange.",
    "is_simulated is true and mode is PAPER on every result.",
    "Stale, crossed, and empty books are rejected before reserve.",
    "CapitalPool reserves both legs or neither. A rejection is a capital conflict.",
    "A partial fill is shrunk to the matched quantity. The excess is flattened immediately.",
    "A one-leg fill is an abnormal close: the filled leg is flattened and the ticket is released.",
    "A hedge is closed by reversing both matched legs, then the whole reservation is released.",
    "The locked amount is the full leg notional. No leverage is assumed.",
)


@dataclass(frozen=True)
class LegPlan:
    """One simulated leg. ``fill_ratio`` is the fraction of ``target_qty`` that prints."""
    fill_ratio: Decimal
    open_price: Decimal
    close_price: Decimal
    excess_exit_price: Decimal
    fee_bps: Decimal
    terminal: str = "FILLED"


@dataclass(frozen=True)
class Episode:
    """One planned two-leg attempt. Leg A is bought, leg B is sold."""
    opportunity_id: str
    underlying: str
    venue_a: str
    venue_b: str
    target_qty: Decimal
    margin: Decimal
    book: str
    leg_a: LegPlan
    leg_b: LegPlan
    pair: str = ""
    direction: str = ""


@dataclass
class _Record:
    opportunity_id: str
    underlying: str
    outcome: str
    reasons: tuple[str, ...]
    unhedged_qty: Decimal
    unhedged_notional: Decimal
    abnormal: bool
    gross: Decimal = ZERO
    fees: Decimal = ZERO
    note: str = ""
    ticket_id: str | None = None
    is_simulated: bool = True
    mode: str = PAPER


@dataclass
class _Held:
    ticket_id: str
    record: _Record
    matched_qty: Decimal
    leg_a: LegPlan
    leg_b: LegPlan
    venue_a: str
    venue_b: str


def unhedged_delta(filled_long: Decimal, filled_short: Decimal) -> Decimal:
    """Signed base residual. Positive means the long leg is ahead of the short leg."""
    return filled_long - filled_short


def unhedged_notional(delta: Decimal, long_price: Decimal, short_price: Decimal) -> Decimal:
    """Quote amount of the unmatched base, marked at the excess leg's fill price."""
    if delta > ZERO:
        return delta * long_price
    if delta < ZERO:
        return (-delta) * short_price
    return ZERO


def _require_positive(name: str, value: Decimal) -> None:
    if isinstance(value, bool) or not isinstance(value, Decimal) or not value.is_finite() or value <= ZERO:
        raise ValueError(f"{name} must be a positive Decimal")


def _fee(qty: Decimal, price: Decimal, bps: Decimal) -> Decimal:
    return qty * price * bps / _BPS


class PaperSession:
    """Simulated dual-leg lifecycle on top of one :class:`CapitalPool`."""

    def __init__(self, pool: CapitalPool) -> None:
        self.pool = pool
        self.attempts = 0
        self.full_hedge = 0
        self.partial_fill = 0
        self.one_leg_fill = 0
        self.capital_conflict = 0
        self.book_reject = 0
        self.not_actionable = 0
        self.gross = ZERO
        self.fees = ZERO
        self.records: list[_Record] = []
        self._held: dict[str, _Held] = {}

    def attempt(self, episode: Episode, *, auto_close: bool = True) -> _Record:
        """Reserve, simulate the entry, and either flatten, hold, or reject."""
        self._validate(episode)
        self.attempts += 1
        if episode.book == "STALE":
            return self._book_reject(episode, STALE_BOOK, "stale book, open refused before reserve")
        if episode.book != OK_BOOK:
            return self._book_reject(episode, DIRTY_BOOK, f"book {episode.book}, open refused before reserve")
        reserved = self.pool.reserve(
            episode.opportunity_id, episode.venue_a, episode.margin, episode.venue_b, episode.margin,
            episode.underlying, pair=episode.pair, direction=episode.direction)
        if isinstance(reserved, AllocationRejection):
            self.capital_conflict += 1
            record = _Record(
                episode.opportunity_id, episode.underlying, CAPITAL_CONFLICT, reserved.reasons,
                ZERO, ZERO, False,
                note="reserve refused: " + ",".join(reserved.reasons) + "; both pools unchanged")
            self.records.append(record)
            return record
        ticket = self.pool.lock(reserved.ticket_id)
        filled_a = episode.target_qty * episode.leg_a.fill_ratio
        filled_b = episode.target_qty * episode.leg_b.fill_ratio
        record = _Record(
            episode.opportunity_id, episode.underlying, "", (), ZERO, ZERO, False, ticket_id=ticket.ticket_id)
        self._cash(record, "BUY", filled_a, episode.leg_a.open_price, episode.leg_a.fee_bps)
        self._cash(record, "SELL", filled_b, episode.leg_b.open_price, episode.leg_b.fee_bps)
        delta = unhedged_delta(filled_a, filled_b)
        record.unhedged_qty = delta
        record.unhedged_notional = unhedged_notional(
            delta, episode.leg_a.open_price, episode.leg_b.open_price)
        outcome = _classify(filled_a, filled_b, episode.target_qty)
        record.outcome = outcome
        if outcome == ONE_LEG_FILL:
            self.one_leg_fill += 1
            record.abnormal = True
            self._flatten_excess(record, episode, filled_a, filled_b)
            self.pool.release(ticket.ticket_id)
            record.note = (
                f"{_leg_terminal(episode)} unhedged_qty={dstr(delta)} "
                f"unhedged_notional={dstr(record.unhedged_notional)}; emergency flatten and release")
        elif outcome == PARTIAL_FILL:
            self.partial_fill += 1
            self._flatten_excess(record, episode, filled_a, filled_b)
            matched = _min(filled_a, filled_b)
            record.note = (
                f"filled A={dstr(filled_a)} B={dstr(filled_b)} unhedged_qty={dstr(delta)} "
                f"unhedged_notional={dstr(record.unhedged_notional)}; excess flattened")
            if auto_close:
                self._close_matched(record, episode, matched)
                self.pool.release(ticket.ticket_id)
                record.note += "; matched hedge closed and margin released"
            else:
                self._hold(ticket, record, matched, episode)
                record.note += "; matched hedge held"
        elif outcome == FULL_HEDGE:
            self.full_hedge += 1
            record.note = "both legs filled"
            if auto_close:
                self._close_matched(record, episode, episode.target_qty)
                self.pool.release(ticket.ticket_id)
                record.note += "; hedge closed and margin released"
            else:
                self._hold(ticket, record, episode.target_qty, episode)
                record.note += "; hedge held"
        else:
            self.pool.release(ticket.ticket_id)
            record.note = "neither leg filled; reservation released"
        self.records.append(record)
        return record

    def close(self, ticket_id: str) -> _Record:
        """Close a held hedge and release its reservation."""
        held = self._held.pop(ticket_id)
        episode_leg = Episode(
            held.record.opportunity_id, held.record.underlying, held.venue_a, held.venue_b,
            held.matched_qty, ZERO, OK_BOOK, held.leg_a, held.leg_b)
        self._close_matched(held.record, episode_leg, held.matched_qty)
        self.pool.release(ticket_id)
        held.record.note += "; hedge closed and margin released"
        return held.record

    def skip_unactionable(self, opportunity_id: str, underlying: str) -> _Record:
        """Phase 15 dry run: a non-actionable row never reaches reserve."""
        self.attempts += 1
        self.not_actionable += 1
        record = _Record(
            opportunity_id, underlying, NOT_ACTIONABLE, (NOT_ACTIONABLE,), ZERO, ZERO, False,
            note="snapshot row is not ACTIONABLE; no reserve")
        self.records.append(record)
        return record

    def reserved_is_zero(self) -> bool:
        return all(self.pool.reserved(venue) == ZERO for venue in VENUES)

    def _book_reject(self, episode: Episode, outcome: str, note: str) -> _Record:
        self.book_reject += 1
        record = _Record(episode.opportunity_id, episode.underlying, outcome, (outcome,), ZERO, ZERO, False, note=note)
        self.records.append(record)
        return record

    def _hold(self, ticket: AllocationTicket, record: _Record, matched: Decimal, episode: Episode) -> None:
        self._held[ticket.ticket_id] = _Held(
            ticket.ticket_id, record, matched, episode.leg_a, episode.leg_b, episode.venue_a, episode.venue_b)

    def _flatten_excess(self, record: _Record, episode: Episode, filled_a: Decimal, filled_b: Decimal) -> None:
        matched = _min(filled_a, filled_b)
        extra_a = filled_a - matched
        extra_b = filled_b - matched
        self._cash(record, "SELL", extra_a, episode.leg_a.excess_exit_price, episode.leg_a.fee_bps)
        self._cash(record, "BUY", extra_b, episode.leg_b.excess_exit_price, episode.leg_b.fee_bps)

    def _close_matched(self, record: _Record, episode: Episode, matched: Decimal) -> None:
        self._cash(record, "SELL", matched, episode.leg_a.close_price, episode.leg_a.fee_bps)
        self._cash(record, "BUY", matched, episode.leg_b.close_price, episode.leg_b.fee_bps)

    def _cash(self, record: _Record, side: str, qty: Decimal, price: Decimal, bps: Decimal) -> None:
        if qty == ZERO:
            return
        _require_positive("fill price", price)
        notion = qty * price
        fee = _fee(qty, price, bps)
        gross = notion if side == "SELL" else -notion
        record.gross += gross
        record.fees += fee
        self.gross += gross
        self.fees += fee

    def _validate(self, episode: Episode) -> None:
        _require_positive("target_qty", episode.target_qty)
        _require_positive("margin", episode.margin)
        for name, leg in (("leg_a", episode.leg_a), ("leg_b", episode.leg_b)):
            if (not isinstance(leg.fill_ratio, Decimal) or leg.fill_ratio < ZERO or leg.fill_ratio > Decimal(1)):
                raise ValueError(f"{name} fill_ratio must be a Decimal from 0 to 1")
            if not isinstance(leg.fee_bps, Decimal) or leg.fee_bps < ZERO:
                raise ValueError(f"{name} fee_bps must be a non-negative Decimal")


def _min(left: Decimal, right: Decimal) -> Decimal:
    return left if left <= right else right


def _classify(filled_a: Decimal, filled_b: Decimal, target: Decimal) -> str:
    if filled_a == ZERO or filled_b == ZERO:
        if filled_a == ZERO and filled_b == ZERO:
            return "NO_FILL"
        return ONE_LEG_FILL
    if filled_a == target and filled_b == target:
        return FULL_HEDGE
    return PARTIAL_FILL


def _leg_terminal(episode: Episode) -> str:
    quiet = episode.leg_a if episode.leg_a.fill_ratio == ZERO else episode.leg_b
    return f"quiet leg {quiet.terminal}"


def _leg(ratio: str, open_px: str, close_px: str, excess_px: str, fee_bps: str, terminal: str = "FILLED") -> LegPlan:
    return LegPlan(Decimal(ratio), Decimal(open_px), Decimal(close_px), Decimal(excess_px), Decimal(fee_bps), terminal)


def builtin_episodes() -> dict[str, Episode]:
    """Fixed plans for the four required situations. Prices and fees are part of the plan."""
    fee_a, fee_b = "2.25", "0.90"
    return {
        "stale": Episode(
            "paper-googl", "GOOGL", "arcus", "entropy", Decimal(1), Decimal(100), "STALE",
            _leg("1", "100", "101", "99", fee_a), _leg("1", "102", "101", "103", fee_b),
            "arcus_entropy", "long_arcus_short_entropy"),
        "full": Episode(
            "paper-nvda", "NVDA", "arcus", "entropy", Decimal(1), Decimal(100), OK_BOOK,
            _leg("1", "100", "101", "99", fee_a), _leg("1", "102", "101", "103", fee_b),
            "arcus_entropy", "long_arcus_short_entropy"),
        "conflict": Episode(
            "paper-tsla", "TSLA", "arcus", "entropy", Decimal(1), Decimal(100), OK_BOOK,
            _leg("1", "100", "101", "99", fee_a), _leg("1", "102", "101", "103", fee_b),
            "arcus_entropy", "long_arcus_short_entropy"),
        "partial": Episode(
            "paper-aapl", "AAPL", "arcus", "lighter", Decimal(1), Decimal(100), OK_BOOK,
            _leg("1", "100", "101", "99", fee_a),
            _leg("0.4", "102", "103", "104", fee_b, "PARTIAL"),
            "arcus_lighter", "long_arcus_short_lighter"),
        "one_leg": Episode(
            "paper-mu", "MU", "arcus", "entropy", Decimal(1), Decimal(50), OK_BOOK,
            _leg("1", "50", "49", "49", fee_a),
            _leg("0", "51", "52", "52", fee_b, "TIMEOUT"),
            "arcus_entropy", "long_arcus_short_entropy"),
    }


def builtin_pool() -> CapitalPool:
    """150 per venue so one 100 margin hedge fits and a second one does not."""
    return CapitalPool(CapitalConfig(
        {venue: Decimal(150) for venue in VENUES}, Decimal(0), Decimal(1000), Decimal(1000), 4))


def run_builtin_suite() -> dict[str, Any]:
    """Stale reject, held hedge, capital conflict, close, partial shrink, one-leg flatten."""
    session = PaperSession(builtin_pool())
    plans = builtin_episodes()
    session.attempt(plans["stale"])
    held = session.attempt(plans["full"], auto_close=False)
    session.attempt(plans["conflict"])
    if held.ticket_id is None:
        raise RuntimeError("full hedge did not reserve")
    session.close(held.ticket_id)
    session.attempt(plans["partial"])
    session.attempt(plans["one_leg"])
    return build_report(session, mode="builtin")


def run_phase15_dry(doc: Mapping[str, Any], notional: Decimal, pool: CapitalPool | None = None) -> dict[str, Any]:
    """Walk a Phase 15 snapshot without reserving. Non-actionable rows stay out of the pools."""
    _require_positive("notional", notional)
    session = PaperSession(pool or CapitalPool(CapitalConfig(
        {venue: Decimal(500) for venue in VENUES}, Decimal("0.2"), Decimal(400), Decimal(50), 4)))
    for candidate in candidates_from_phase15(doc, notional):
        if candidate.status != ACTIONABLE:
            session.skip_unactionable(candidate.opportunity_id, candidate.underlying)
            continue
        session.attempt(Episode(
            candidate.opportunity_id, candidate.underlying, candidate.venue_a, candidate.venue_b,
            notional, notional, "STALE",
            _leg("1", "1", "1", "1", "1"), _leg("1", "1", "1", "1", "1"),
            candidate.pair, candidate.direction))
    return build_report(session, mode="phase15-dry")


def build_report(session: PaperSession, *, mode: str) -> dict[str, Any]:
    venues = {}
    flat = True
    for venue in VENUES:
        reserved = session.pool.reserved(venue)
        if reserved != ZERO:
            flat = False
        venues[venue] = {
            "initial_usd": dstr(session.pool.config.balances[venue]) or "0",
            "reserved_usd": dstr(reserved) or "0",
            "available_usd": dstr(session.pool.available(venue)) or "0",
            "flat": reserved == ZERO,
        }
    episodes = []
    for record in session.records:
        if not record.is_simulated or record.mode != PAPER:
            raise RuntimeError("paper result lost its simulated marker")
        episodes.append({
            "opportunity_id": record.opportunity_id,
            "underlying": record.underlying,
            "outcome": record.outcome,
            "reasons": list(record.reasons),
            "unhedged_qty": dstr(record.unhedged_qty),
            "unhedged_notional": dstr(record.unhedged_notional),
            "abnormal": record.abnormal,
            "gross_pnl": dstr(record.gross),
            "fees": dstr(record.fees),
            "net_pnl": dstr(record.gross - record.fees),
            "note": record.note,
            "ticket_id": record.ticket_id,
            "is_simulated": True,
            "mode": PAPER,
        })
    net = session.gross - session.fees
    return {
        "schema": 1,
        "phase": 17,
        "is_simulated": True,
        "mode": PAPER,
        "run": mode,
        "read_only": True,
        "policy": list(POLICY),
        "stats": {
            "attempts": session.attempts,
            "full_hedge": session.full_hedge,
            "partial_fill": session.partial_fill,
            "one_leg_fill": session.one_leg_fill,
            "capital_conflict": session.capital_conflict,
            "book_reject": session.book_reject,
            "not_actionable": session.not_actionable,
            "gross_pnl": dstr(session.gross),
            "fees": dstr(session.fees),
            "net_pnl": dstr(net),
        },
        "reconciliation": {"venues": venues, "all_reserved_zero": flat and session.reserved_is_zero()},
        "episodes": episodes,
    }


def render_text(report: Mapping[str, Any]) -> str:
    stats = report["stats"]
    lines = [
        f"phase17 paper trading  mode={report['mode']}  is_simulated=true  run={report['run']}",
        "scenarios:",
    ]
    if not report["episodes"]:
        lines.append("  (none)")
    for row in report["episodes"]:
        lines.append(f"  {row['outcome']:<18} {row['underlying']:<8} {row['note']}")
    lines.append(
        "stats: "
        f"attempts={stats['attempts']} full_hedge={stats['full_hedge']} "
        f"partial_fill={stats['partial_fill']} one_leg_fill={stats['one_leg_fill']} "
        f"capital_conflict={stats['capital_conflict']} book_reject={stats['book_reject']} "
        f"not_actionable={stats['not_actionable']}")
    lines.append(f"pnl: gross={stats['gross_pnl']} fees={stats['fees']} net={stats['net_pnl']}")
    lines.append("venue reconciliation:")
    for venue in VENUES:
        book = report["reconciliation"]["venues"][venue]
        lines.append(
            f"  {venue}: initial={book['initial_usd']} reserved={book['reserved_usd']} "
            f"available={book['available_usd']} flat={book['flat']}")
    lines.append(f"reserved_all_zero={report['reconciliation']['all_reserved_zero']}")
    return "\n".join(lines) + "\n"
