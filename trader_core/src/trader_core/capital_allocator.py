"""Phase 16 offline capital allocation. No network, no credentials, no orders.

Arcus, Entropy and Lighter each have their own margin pool. A dollar reserved on one
venue cannot fund another venue, and it cannot be reserved for a second opportunity
until that ticket is released.

``reserve`` checks both legs and every limit before it moves any balance. A failure
leaves both pools unchanged. ``lock`` keeps the same funds occupied. ``release``
returns them to the venue that posted them.

Only ``ACTIONABLE`` candidates are offered to ``reserve``. Anything else is rejected
as ``NOT_ACTIONABLE`` and does not touch the pools.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Mapping, Sequence

from trader_core.dec import ZERO, D, dstr
from trader_core.opportunity_ranker import ACTIONABLE

VENUES = ("arcus", "entropy", "lighter")
RESERVED = "RESERVED"
LOCKED = "LOCKED"
RELEASED = "RELEASED"
OPEN_STATES = frozenset({RESERVED, LOCKED})

NOT_ACTIONABLE = "NOT_ACTIONABLE"
INSUFFICIENT_VENUE_MARGIN = "INSUFFICIENT_VENUE_MARGIN"
ASSET_LIMIT_EXCEEDED = "ASSET_LIMIT_EXCEEDED"
VENUE_LIMIT_EXCEEDED = "VENUE_LIMIT_EXCEEDED"
MAX_CONCURRENT_REACHED = "MAX_CONCURRENT_REACHED"
DUPLICATE_UNDERLYING = "DUPLICATE_UNDERLYING"
ALREADY_RESERVED = "ALREADY_RESERVED"
INVALID_LEG = "INVALID_LEG"
REJECT_REASONS = (
    NOT_ACTIONABLE, INSUFFICIENT_VENUE_MARGIN, ASSET_LIMIT_EXCEEDED, VENUE_LIMIT_EXCEEDED,
    MAX_CONCURRENT_REACHED, DUPLICATE_UNDERLYING, ALREADY_RESERVED, INVALID_LEG,
)

POLICY = (
    "Each venue's margin is its own. Reserved funds do not move between Arcus, Entropy and Lighter.",
    "safety reserve = initial balance * reserve_ratio. That slice is never allocated.",
    "available = initial - safety reserve - open reservations.",
    "A reservation charges both legs or neither.",
    "Asset exposure of one ticket is the larger leg. The same underlying cannot have two open tickets.",
    "Only ACTIONABLE candidates are reserved. Other statuses are NOT_ACTIONABLE.",
    "The simulated charge is the full leg notional. No leverage is assumed.",
)


@dataclass(frozen=True)
class CapitalConfig:
    """Limits for one simulation. Every money field is a Decimal."""
    balances: Mapping[str, Decimal]
    reserve_ratio: Decimal
    max_venue_exposure_usd: Decimal
    max_asset_exposure_usd: Decimal
    max_concurrent_positions: int

    def __post_init__(self) -> None:
        if set(self.balances) != set(VENUES):
            raise ValueError("balances must cover arcus, entropy and lighter")
        for venue, amount in self.balances.items():
            _require_money(f"balance[{venue}]", amount)
        _require_money("reserve_ratio", self.reserve_ratio)
        _require_money("max_venue_exposure_usd", self.max_venue_exposure_usd)
        _require_money("max_asset_exposure_usd", self.max_asset_exposure_usd)
        if self.reserve_ratio < ZERO or self.reserve_ratio > Decimal(1):
            raise ValueError("reserve_ratio must be between 0 and 1")
        if not isinstance(self.max_concurrent_positions, int) or isinstance(self.max_concurrent_positions, bool):
            raise TypeError("max_concurrent_positions must be an int")
        if self.max_concurrent_positions < 0:
            raise ValueError("max_concurrent_positions must be >= 0")


@dataclass(frozen=True)
class AllocationTicket:
    """One atomic two-leg reservation. ``state`` is RESERVED, LOCKED, or RELEASED."""
    ticket_id: str
    opportunity_id: str
    venue_a: str
    amount_a: Decimal
    venue_b: str
    amount_b: Decimal
    underlying: str
    asset_exposure: Decimal
    pair: str
    direction: str
    state: str


@dataclass(frozen=True)
class AllocationRejection:
    opportunity_id: str
    underlying: str
    pair: str
    direction: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Candidate:
    opportunity_id: str
    status: str
    underlying: str
    venue_a: str
    venue_b: str
    amount_a: Decimal
    amount_b: Decimal
    pair: str = ""
    direction: str = ""


@dataclass(frozen=True)
class AllocationRun:
    allocated: tuple[AllocationTicket, ...]
    rejected: tuple[AllocationRejection, ...]


def _require_money(name: str, value: Decimal) -> None:
    if isinstance(value, bool) or not isinstance(value, Decimal) or not value.is_finite() or value < ZERO:
        raise TypeError(f"{name} must be a non-negative finite Decimal")


def _ticket_amount(ticket: AllocationTicket, venue: str) -> Decimal:
    total = ZERO
    if ticket.venue_a == venue:
        total += ticket.amount_a
    if ticket.venue_b == venue:
        total += ticket.amount_b
    return total


class CapitalPool:
    """Three independent margin pools and the reserve / lock / release ledger."""

    def __init__(self, config: CapitalConfig) -> None:
        self.config = config
        self._safety = {venue: config.balances[venue] * config.reserve_ratio for venue in VENUES}
        self._allocatable = {venue: config.balances[venue] - self._safety[venue] for venue in VENUES}
        self._reserved: dict[str, Decimal] = {venue: ZERO for venue in VENUES}
        self._tickets: dict[str, AllocationTicket] = {}
        self._seq = 0

    def safety_reserve(self, venue: str) -> Decimal:
        return self._safety[venue]

    def allocatable(self, venue: str) -> Decimal:
        return self._allocatable[venue]

    def reserved(self, venue: str) -> Decimal:
        return self._reserved[venue]

    def available(self, venue: str) -> Decimal:
        return self._allocatable[venue] - self._reserved[venue]

    def ticket(self, ticket_id: str) -> AllocationTicket:
        try:
            return self._tickets[ticket_id]
        except KeyError as exc:
            raise KeyError(f"unknown ticket {ticket_id}") from exc

    def open_tickets(self) -> tuple[AllocationTicket, ...]:
        return tuple(ticket for ticket in self._tickets.values() if ticket.state in OPEN_STATES)

    def reserve(self, opportunity_id: str, venue_a: str, amount_a: Decimal, venue_b: str, amount_b: Decimal,
                underlying: str, *, pair: str = "", direction: str = "") -> AllocationTicket | AllocationRejection:
        """Occupy both legs, or neither. A rejection does not change any balance."""
        _require_money("amount_a", amount_a)
        _require_money("amount_b", amount_b)
        reasons = self._reject_reasons(opportunity_id, venue_a, amount_a, venue_b, amount_b, underlying)
        if reasons:
            return AllocationRejection(opportunity_id, underlying, pair, direction, tuple(reasons))
        self._seq += 1
        exposure = amount_a if amount_a >= amount_b else amount_b
        ticket = AllocationTicket(
            f"alloc-{self._seq}", opportunity_id, venue_a, amount_a, venue_b, amount_b, underlying, exposure,
            pair, direction, RESERVED)
        self._tickets[ticket.ticket_id] = ticket
        self._reserved[venue_a] += amount_a
        self._reserved[venue_b] += amount_b
        self._check_invariant()
        return ticket

    def lock(self, ticket_id: str) -> AllocationTicket:
        """Mark a reservation locked. The same funds stay occupied and are not reserved again."""
        current = self.ticket(ticket_id)
        if current.state != RESERVED:
            raise ValueError(f"ticket {ticket_id} is {current.state}, only RESERVED can lock")
        locked = replace(current, state=LOCKED)
        self._tickets[ticket_id] = locked
        self._check_invariant()
        return locked

    def release(self, ticket_id: str) -> AllocationTicket:
        """Return both legs of an open ticket to their own venues."""
        current = self.ticket(ticket_id)
        if current.state not in OPEN_STATES:
            raise ValueError(f"ticket {ticket_id} is {current.state} and cannot be released")
        self._reserved[current.venue_a] -= current.amount_a
        self._reserved[current.venue_b] -= current.amount_b
        released = replace(current, state=RELEASED)
        self._tickets[ticket_id] = released
        self._check_invariant()
        return released

    def allocate(self, candidates: Sequence[Candidate]) -> AllocationRun:
        """Walk candidates in the given order. Non-actionable rows never reach ``reserve``."""
        allocated: list[AllocationTicket] = []
        rejected: list[AllocationRejection] = []
        for candidate in candidates:
            if candidate.status != ACTIONABLE:
                rejected.append(AllocationRejection(
                    candidate.opportunity_id, candidate.underlying, candidate.pair, candidate.direction,
                    (NOT_ACTIONABLE,)))
                continue
            result = self.reserve(
                candidate.opportunity_id, candidate.venue_a, candidate.amount_a, candidate.venue_b,
                candidate.amount_b, candidate.underlying, pair=candidate.pair, direction=candidate.direction)
            if isinstance(result, AllocationRejection):
                rejected.append(result)
            else:
                allocated.append(result)
        return AllocationRun(tuple(allocated), tuple(rejected))

    def _reject_reasons(self, opportunity_id: str, venue_a: str, amount_a: Decimal, venue_b: str,
                        amount_b: Decimal, underlying: str) -> list[str]:
        if (venue_a not in self._reserved or venue_b not in self._reserved or venue_a == venue_b
                or amount_a <= ZERO or amount_b <= ZERO or not underlying or not opportunity_id):
            return [INVALID_LEG]
        reasons: list[str] = []
        if any(ticket.opportunity_id == opportunity_id and ticket.state in OPEN_STATES
               for ticket in self._tickets.values()):
            reasons.append(ALREADY_RESERVED)
        if any(ticket.underlying == underlying and ticket.state in OPEN_STATES
               for ticket in self._tickets.values()):
            reasons.append(DUPLICATE_UNDERLYING)
        open_count = sum(1 for ticket in self._tickets.values() if ticket.state in OPEN_STATES)
        if open_count >= self.config.max_concurrent_positions:
            reasons.append(MAX_CONCURRENT_REACHED)
        if self._over_venue(venue_a, amount_a) or self._over_venue(venue_b, amount_b):
            reasons.append(VENUE_LIMIT_EXCEEDED)
        exposure = amount_a if amount_a >= amount_b else amount_b
        held = sum((ticket.asset_exposure for ticket in self._tickets.values()
                    if ticket.underlying == underlying and ticket.state in OPEN_STATES), ZERO)
        if held + exposure > self.config.max_asset_exposure_usd:
            reasons.append(ASSET_LIMIT_EXCEEDED)
        if amount_a > self.available(venue_a) or amount_b > self.available(venue_b):
            reasons.append(INSUFFICIENT_VENUE_MARGIN)
        return reasons

    def _over_venue(self, venue: str, amount: Decimal) -> bool:
        return self._reserved[venue] + amount > self.config.max_venue_exposure_usd

    def _check_invariant(self) -> None:
        for venue in VENUES:
            occupied = sum((_ticket_amount(ticket, venue) for ticket in self._tickets.values()
                            if ticket.state in OPEN_STATES), ZERO)
            if occupied != self._reserved[venue]:
                raise RuntimeError(f"{venue} reservation ledger drifted")
            if self._reserved[venue] < ZERO or self._reserved[venue] > self._allocatable[venue]:
                raise RuntimeError(f"{venue} reservation left the allocatable balance")


def candidates_from_phase15(doc: Mapping[str, Any], notional: Decimal) -> list[Candidate]:
    """Phase 15 directions in priority order. Both legs are charged the full notional."""
    _require_money("notional", notional)
    if notional <= ZERO:
        raise ValueError("notional must be positive")
    rows = doc.get("opportunities")
    if not isinstance(rows, list):
        raise ValueError("phase 15 report has no opportunities")

    def sort_key(row: Mapping[str, Any]) -> tuple:
        net = row.get("net_spread_bps")
        return (
            0 if row.get("status") == ACTIONABLE else 1,
            net is None,
            -(D(net) if isinstance(net, str) else ZERO),
            str(row.get("underlying") or ""),
            str(row.get("direction") or ""),
        )

    ordered = sorted((row for row in rows if isinstance(row, Mapping)), key=sort_key)
    out: list[Candidate] = []
    for row in ordered:
        pair = str(row.get("pair") or "")
        underlying = str(row.get("underlying") or "")
        direction = str(row.get("direction") or "")
        out.append(Candidate(
            opportunity_id=f"{pair}:{underlying}:{direction}",
            status=str(row.get("status") or ""),
            underlying=underlying,
            venue_a=str(row.get("long_exchange") or ""),
            venue_b=str(row.get("short_exchange") or ""),
            amount_a=notional,
            amount_b=notional,
            pair=pair,
            direction=direction,
        ))
    return out


def build_demo_candidates(notional: Decimal, oversized: Decimal) -> list[Candidate]:
    """A short list that collides on underlying, venue cap, concurrency, margin and status."""
    _require_money("notional", notional)
    _require_money("oversized", oversized)

    def row(opp_id: str, status: str, underlying: str, venue_a: str, venue_b: str,
            amount: Decimal, pair: str, direction: str) -> Candidate:
        return Candidate(opp_id, status, underlying, venue_a, venue_b, amount, amount, pair, direction)

    return [
        row("demo-nvda", ACTIONABLE, "NVDA", "arcus", "entropy", notional,
            "arcus_entropy", "long_arcus_short_entropy"),
        row("demo-aapl", ACTIONABLE, "AAPL", "arcus", "entropy", notional,
            "arcus_entropy", "long_arcus_short_entropy"),
        row("demo-mu", ACTIONABLE, "MU", "arcus", "entropy", notional,
            "arcus_entropy", "long_arcus_short_entropy"),
        row("demo-nvda-2", ACTIONABLE, "NVDA", "entropy", "lighter", notional,
            "entropy_lighter", "long_entropy_short_lighter"),
        row("demo-amd", ACTIONABLE, "AMD", "arcus", "lighter", oversized,
            "arcus_lighter", "long_arcus_short_lighter"),
        row("demo-tsla", "FILTERED", "TSLA", "arcus", "lighter", notional,
            "arcus_lighter", "long_arcus_short_lighter"),
    ]


def reason_counts(rejected: Sequence[AllocationRejection]) -> dict[str, int]:
    counts = {reason: 0 for reason in REJECT_REASONS}
    for item in rejected:
        for reason in item.reasons:
            counts[reason] = counts.get(reason, 0) + 1
    return counts


def _money_map(pool: CapitalPool) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for venue in VENUES:
        out[venue] = {
            "initial_usd": dstr(pool.config.balances[venue]) or "0",
            "safety_reserve_usd": dstr(pool.safety_reserve(venue)) or "0",
            "allocatable_usd": dstr(pool.allocatable(venue)) or "0",
            "reserved_usd": dstr(pool.reserved(venue)) or "0",
            "available_usd": dstr(pool.available(venue)) or "0",
        }
    return out


def _ticket_row(ticket: AllocationTicket) -> dict[str, str]:
    return {
        "ticket_id": ticket.ticket_id,
        "opportunity_id": ticket.opportunity_id,
        "underlying": ticket.underlying,
        "pair": ticket.pair,
        "direction": ticket.direction,
        "venue_a": ticket.venue_a,
        "amount_a": dstr(ticket.amount_a) or "0",
        "venue_b": ticket.venue_b,
        "amount_b": dstr(ticket.amount_b) or "0",
        "asset_exposure": dstr(ticket.asset_exposure) or "0",
        "state": ticket.state,
    }


def _rejection_row(item: AllocationRejection) -> dict[str, Any]:
    return {
        "opportunity_id": item.opportunity_id,
        "underlying": item.underlying,
        "pair": item.pair,
        "direction": item.direction,
        "reasons": list(item.reasons),
    }


def build_allocation_report(*, pool: CapitalPool, run: AllocationRun, mode: str, notional: Decimal) -> dict[str, Any]:
    return {
        "schema": 1,
        "phase": 16,
        "read_only": True,
        "mode": mode,
        "notional_usd": dstr(notional),
        "policy": list(POLICY),
        "limits": {
            "reserve_ratio": dstr(pool.config.reserve_ratio),
            "max_venue_exposure_usd": dstr(pool.config.max_venue_exposure_usd),
            "max_asset_exposure_usd": dstr(pool.config.max_asset_exposure_usd),
            "max_concurrent_positions": pool.config.max_concurrent_positions,
        },
        "venues": _money_map(pool),
        "allocated_count": len(run.allocated),
        "rejected_count": len(run.rejected),
        "reject_reason_counts": reason_counts(run.rejected),
        "allocated": [_ticket_row(ticket) for ticket in run.allocated],
        "rejected": [_rejection_row(item) for item in run.rejected],
    }


def render_text(report: Mapping[str, Any]) -> str:
    limits = report["limits"]
    lines = [
        f"phase16 capital allocation  mode={report['mode']}  notional_usd={report['notional_usd']}",
        "limits: "
        f"reserve_ratio={limits['reserve_ratio']} "
        f"max_venue_usd={limits['max_venue_exposure_usd']} "
        f"max_asset_usd={limits['max_asset_exposure_usd']} "
        f"max_concurrent={limits['max_concurrent_positions']}",
        "venues:",
    ]
    for venue in VENUES:
        book = report["venues"][venue]
        lines.append(
            f"  {venue}: initial={book['initial_usd']} safety_reserve={book['safety_reserve_usd']} "
            f"allocatable={book['allocatable_usd']} reserved={book['reserved_usd']} "
            f"available={book['available_usd']}")
    counts = report["reject_reason_counts"]
    lines.append(f"allocated: {report['allocated_count']}  rejected: {report['rejected_count']}")
    lines.append("reject reasons: " + " ".join(f"{reason}={counts.get(reason, 0)}" for reason in REJECT_REASONS))
    lines.append("allocated opportunities:")
    if not report["allocated"]:
        lines.append("  (none)")
    for row in report["allocated"]:
        lines.append(
            f"  {row['ticket_id']} {row['underlying']} {row['pair']} {row['direction']} "
            f"{row['venue_a']}={row['amount_a']} {row['venue_b']}={row['amount_b']} {row['state']}")
    lines.append("rejected opportunities:")
    rejected = report["rejected"]
    if not rejected:
        lines.append("  (none)")
    shown = rejected if len(rejected) <= 12 else rejected[:5]
    for row in shown:
        lines.append(f"  {row['opportunity_id']} {row['underlying']} {','.join(row['reasons'])}")
    if len(rejected) > 12:
        lines.append(f"  ... {len(rejected) - 5} more rejected rows omitted; reason counts above are complete")
    return "\n".join(lines) + "\n"
