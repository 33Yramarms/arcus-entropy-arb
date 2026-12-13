"""Phase 16: atomic margin reservation, no double spend, and actionable-only allocation."""
from __future__ import annotations

from decimal import Decimal

import pytest

from trader_core.capital_allocator import (
    ALREADY_RESERVED, ASSET_LIMIT_EXCEEDED, DUPLICATE_UNDERLYING, INSUFFICIENT_VENUE_MARGIN, INVALID_LEG,
    LOCKED, MAX_CONCURRENT_REACHED, NOT_ACTIONABLE, RELEASED, RESERVED, VENUE_LIMIT_EXCEEDED, AllocationRejection,
    AllocationTicket, Candidate, CapitalConfig, CapitalPool,
)
from trader_core.opportunity_ranker import ACTIONABLE

ZERO = Decimal(0)


def _config(*, arcus: str = "100", entropy: str = "100", lighter: str = "100", ratio: str = "0",
            venue: str = "1000", asset: str = "1000", concurrent: int = 10) -> CapitalConfig:
    return CapitalConfig(
        {"arcus": Decimal(arcus), "entropy": Decimal(entropy), "lighter": Decimal(lighter)},
        Decimal(ratio), Decimal(venue), Decimal(asset), concurrent)


def _candidate(opp: str, underlying: str, status: str = ACTIONABLE, venue_a: str = "arcus",
               venue_b: str = "entropy", amount: str = "50") -> Candidate:
    return Candidate(opp, status, underlying, venue_a, venue_b, Decimal(amount), Decimal(amount),
                     f"{venue_a}_{venue_b}", f"long_{venue_a}_short_{venue_b}")


def test_second_reservation_cannot_spend_the_same_margin() -> None:
    pool = CapitalPool(_config())
    first = pool.reserve("nvda-1", "arcus", Decimal(60), "entropy", Decimal(60), "NVDA")
    assert isinstance(first, AllocationTicket)
    before_arcus, before_entropy = pool.reserved("arcus"), pool.reserved("entropy")
    second = pool.reserve("aapl-1", "arcus", Decimal(60), "entropy", Decimal(60), "AAPL")
    assert isinstance(second, AllocationRejection)
    assert second.reasons == (INSUFFICIENT_VENUE_MARGIN,)
    assert pool.reserved("arcus") == before_arcus == Decimal(60)
    assert pool.reserved("entropy") == before_entropy == Decimal(60)
    assert pool.available("arcus") == Decimal(40)
    assert pool.reserved("lighter") == ZERO


def test_failed_leg_does_not_keep_the_other_leg() -> None:
    pool = CapitalPool(_config(arcus="100", entropy="10"))
    rejected = pool.reserve("nvda-1", "arcus", Decimal(50), "entropy", Decimal(50), "NVDA")
    assert isinstance(rejected, AllocationRejection)
    assert rejected.reasons == (INSUFFICIENT_VENUE_MARGIN,)
    assert pool.reserved("arcus") == ZERO
    assert pool.reserved("entropy") == ZERO
    assert pool.open_tickets() == ()


def test_release_returns_margin_for_a_new_reservation() -> None:
    pool = CapitalPool(_config())
    first = pool.reserve("nvda-1", "arcus", Decimal(60), "entropy", Decimal(60), "NVDA")
    assert isinstance(first, AllocationTicket)
    locked = pool.lock(first.ticket_id)
    assert locked.state == LOCKED
    assert pool.available("arcus") == Decimal(40)
    released = pool.release(first.ticket_id)
    assert released.state == RELEASED
    assert pool.reserved("arcus") == ZERO and pool.reserved("entropy") == ZERO
    assert pool.available("arcus") == Decimal(100)
    again = pool.reserve("nvda-1", "arcus", Decimal(60), "entropy", Decimal(60), "NVDA")
    assert isinstance(again, AllocationTicket)
    assert again.state == RESERVED
    assert pool.reserved("arcus") == Decimal(60)
    with pytest.raises(ValueError):
        pool.release(first.ticket_id)
    with pytest.raises(KeyError):
        pool.release("missing")


def test_open_ticket_blocks_the_same_opportunity_and_the_same_underlying() -> None:
    pool = CapitalPool(_config(asset="200"))
    first = pool.reserve("nvda-1", "arcus", Decimal(50), "entropy", Decimal(50), "NVDA")
    assert isinstance(first, AllocationTicket)
    duplicate_id = pool.reserve("nvda-1", "lighter", Decimal(50), "entropy", Decimal(50), "AAPL")
    duplicate_name = pool.reserve("nvda-2", "entropy", Decimal(50), "lighter", Decimal(50), "NVDA")
    assert isinstance(duplicate_id, AllocationRejection)
    assert ALREADY_RESERVED in duplicate_id.reasons
    assert isinstance(duplicate_name, AllocationRejection)
    assert duplicate_name.reasons == (DUPLICATE_UNDERLYING,)
    assert pool.reserved("lighter") == ZERO
    assert len(pool.open_tickets()) == 1


def test_venue_asset_and_concurrency_caps_reject_without_charging() -> None:
    venue_pool = CapitalPool(_config(venue="40"))
    venue_hit = venue_pool.reserve("nvda-1", "arcus", Decimal(50), "entropy", Decimal(50), "NVDA")
    assert isinstance(venue_hit, AllocationRejection)
    assert venue_hit.reasons == (VENUE_LIMIT_EXCEEDED,)
    assert venue_pool.reserved("arcus") == ZERO

    asset_pool = CapitalPool(_config(asset="40"))
    asset_hit = asset_pool.reserve("nvda-1", "arcus", Decimal(50), "entropy", Decimal(50), "NVDA")
    assert isinstance(asset_hit, AllocationRejection)
    assert asset_hit.reasons == (ASSET_LIMIT_EXCEEDED,)

    concurrent = CapitalPool(_config(concurrent=1))
    assert isinstance(concurrent.reserve("nvda-1", "arcus", Decimal(10), "entropy", Decimal(10), "NVDA"),
                     AllocationTicket)
    blocked = concurrent.reserve("aapl-1", "arcus", Decimal(10), "entropy", Decimal(10), "AAPL")
    assert isinstance(blocked, AllocationRejection)
    assert blocked.reasons == (MAX_CONCURRENT_REACHED,)
    assert concurrent.reserved("arcus") == Decimal(10)


def test_non_actionable_rows_are_not_allocated() -> None:
    pool = CapitalPool(_config())
    run = pool.allocate([
        _candidate("nvda", "NVDA", ACTIONABLE),
        _candidate("aapl", "AAPL", "FILTERED"),
        _candidate("mu", "MU", "WATCH_ONLY"),
    ])
    assert [ticket.opportunity_id for ticket in run.allocated] == ["nvda"]
    assert [item.reasons for item in run.rejected] == [(NOT_ACTIONABLE,), (NOT_ACTIONABLE,)]
    assert pool.reserved("arcus") == Decimal(50)
    assert pool.reserved("entropy") == Decimal(50)
    assert pool.reserved("lighter") == ZERO


def test_same_venue_leg_is_rejected() -> None:
    pool = CapitalPool(_config())
    rejected = pool.reserve("nvda-1", "arcus", Decimal(10), "arcus", Decimal(10), "NVDA")
    assert isinstance(rejected, AllocationRejection)
    assert rejected.reasons == (INVALID_LEG,)
    assert pool.reserved("arcus") == ZERO


def test_safety_reserve_is_not_allocatable() -> None:
    pool = CapitalPool(_config(arcus="500", entropy="500", lighter="500", ratio="0.2", venue="1000", asset="1000"))
    assert pool.safety_reserve("arcus") == Decimal(100)
    assert pool.allocatable("entropy") == Decimal(400)
    assert pool.available("lighter") == Decimal(400)
    filled = pool.reserve("nvda-1", "arcus", Decimal(400), "entropy", Decimal(400), "NVDA")
    assert isinstance(filled, AllocationTicket)
    overflow = pool.reserve("aapl-1", "arcus", Decimal(1), "lighter", Decimal(1), "AAPL")
    assert isinstance(overflow, AllocationRejection)
    assert INSUFFICIENT_VENUE_MARGIN in overflow.reasons
    assert pool.available("arcus") == ZERO
