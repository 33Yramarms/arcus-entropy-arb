"""Phase 17: simulated dual-leg lifecycle, unhedged delta, and full margin release."""
from __future__ import annotations

from decimal import Decimal

from trader_core.capital_allocator import VENUES
from trader_core.multi_asset_paper import (
    CAPITAL_CONFLICT, DIRTY_BOOK, FULL_HEDGE, ONE_LEG_FILL, PAPER, PARTIAL_FILL, STALE_BOOK,
    PaperSession, builtin_episodes, builtin_pool, run_builtin_suite, run_phase15_dry, unhedged_delta,
    unhedged_notional,
)


def _session() -> PaperSession:
    return PaperSession(builtin_pool())


def test_unhedged_delta_marks_the_excess_leg() -> None:
    delta = unhedged_delta(Decimal(1), Decimal("0.4"))
    assert delta == Decimal("0.6")
    assert unhedged_notional(delta, Decimal(100), Decimal(102)) == Decimal(60)
    assert unhedged_delta(Decimal("0.4"), Decimal(1)) == Decimal("-0.6")
    assert unhedged_notional(Decimal("-0.6"), Decimal(100), Decimal(102)) == Decimal("61.2")


def test_full_hedge_closes_and_releases_the_whole_reservation() -> None:
    session = _session()
    done = session.attempt(builtin_episodes()["full"])
    assert done.outcome == FULL_HEDGE
    assert done.is_simulated is True and done.mode == PAPER
    assert done.abnormal is False
    assert done.unhedged_qty == Decimal(0)
    assert done.gross == Decimal(2)
    assert done.fees > Decimal(0)
    assert session.reserved_is_zero()
    for venue in VENUES:
        assert session.pool.reserved(venue) == Decimal(0)
        assert session.pool.available(venue) == Decimal(150)


def test_partial_fill_flattens_the_unhedged_quantity() -> None:
    session = _session()
    done = session.attempt(builtin_episodes()["partial"])
    assert done.outcome == PARTIAL_FILL
    assert done.unhedged_qty == Decimal("0.6")
    assert done.unhedged_notional == Decimal(60)
    assert done.gross == Decimal("-0.6")
    assert done.is_simulated is True
    assert session.reserved_is_zero()
    assert "excess flattened" in done.note


def test_one_leg_fill_is_an_abnormal_flatten() -> None:
    session = _session()
    done = session.attempt(builtin_episodes()["one_leg"])
    assert done.outcome == ONE_LEG_FILL
    assert done.abnormal is True
    assert done.unhedged_qty == Decimal(1)
    assert done.unhedged_notional == Decimal(50)
    assert done.gross == Decimal(-1)
    assert "TIMEOUT" in done.note
    assert session.reserved_is_zero()
    assert session.pool.available("arcus") == Decimal(150)


def test_stale_and_dirty_books_do_not_reserve() -> None:
    session = _session()
    stale = session.attempt(builtin_episodes()["stale"])
    assert stale.outcome == STALE_BOOK
    assert stale.reasons == (STALE_BOOK,)
    crossed = builtin_episodes()["stale"]
    dirty = session.attempt(type(crossed)(
        "paper-dirty", "QQQ", crossed.venue_a, crossed.venue_b, crossed.target_qty, crossed.margin,
        "CROSSED", crossed.leg_a, crossed.leg_b))
    assert dirty.outcome == DIRTY_BOOK
    assert session.book_reject == 2
    assert session.reserved_is_zero()
    assert session.pool.open_tickets() == ()


def test_capital_conflict_does_not_double_spend_and_release_frees_the_pool() -> None:
    session = _session()
    held = session.attempt(builtin_episodes()["full"], auto_close=False)
    assert held.outcome == FULL_HEDGE
    assert session.pool.reserved("arcus") == Decimal(100)
    assert session.pool.reserved("entropy") == Decimal(100)
    blocked = session.attempt(builtin_episodes()["conflict"])
    assert blocked.outcome == CAPITAL_CONFLICT
    assert "INSUFFICIENT_VENUE_MARGIN" in blocked.reasons
    assert session.pool.reserved("arcus") == Decimal(100)
    assert session.pool.reserved("lighter") == Decimal(0)
    assert held.ticket_id is not None
    session.close(held.ticket_id)
    assert session.reserved_is_zero()
    again = session.attempt(builtin_episodes()["conflict"])
    assert again.outcome == FULL_HEDGE
    assert session.reserved_is_zero()


def test_builtin_suite_marks_paper_and_returns_every_pool_to_flat() -> None:
    report = run_builtin_suite()
    assert report["is_simulated"] is True
    assert report["mode"] == PAPER
    stats = report["stats"]
    assert stats["attempts"] == 5
    assert stats["full_hedge"] == 1
    assert stats["partial_fill"] == 1
    assert stats["one_leg_fill"] == 1
    assert stats["capital_conflict"] == 1
    assert stats["book_reject"] == 1
    assert report["reconciliation"]["all_reserved_zero"] is True
    for row in report["episodes"]:
        assert row["is_simulated"] is True and row["mode"] == PAPER
    assert all(book["flat"] is True for book in report["reconciliation"]["venues"].values())


def test_phase15_snapshot_dry_run_does_not_reserve() -> None:
    doc = {"opportunities": [{
        "pair": "arcus_entropy", "underlying": "NVDA", "direction": "long_arcus_short_entropy",
        "status": "FILTERED", "net_spread_bps": None,
        "long_exchange": "arcus", "short_exchange": "entropy",
    }]}
    report = run_phase15_dry(doc, Decimal(50))
    assert report["is_simulated"] is True
    assert report["stats"]["not_actionable"] == 1
    assert report["stats"]["full_hedge"] == 0
    assert report["reconciliation"]["all_reserved_zero"] is True
