"""Phase 15: depth VWAP, mismatch guard, unknown fees, and the US session clock."""
from __future__ import annotations

from decimal import Decimal

from trader_core.dec import D, dstr
from trader_core.models import OrderLevel
from trader_core.opportunity_ranker import (
    ACTIONABLE, CRYPTO_24_7, FEE_UNKNOWN, FILTERED, INSUFFICIENT_DEPTH, NET_SPREAD_BELOW_MIN,
    SESSION_UNKNOWN, SUSPECTED_ASSET_MISMATCH, US_EXTENDED_OR_CLOSED, US_REGULAR, WATCH_ONLY_UNVERIFIED,
    FeeQuote, build_opportunity_report, fees_from_arcus_markets, fees_from_entropy_meta, rank_directions,
    session_for_class,
)
from trader_core.universe_scanner import gross_spread_bps

NOTIONAL = Decimal(50)
DIVERGENCE = Decimal(500)
MIN_NET = Decimal(0)
NOW = 1797260400000  # 2026-12-14 15:00:00 UTC, Monday 10:00 EST


def _lvl(price: str, size: str = "10") -> OrderLevel:
    return OrderLevel(D(price), D(size))


def _book(bid: str, ask: str, size: str = "10") -> tuple[tuple[OrderLevel, ...], tuple[OrderLevel, ...]]:
    return (_lvl(bid, size),), (_lvl(ask, size),)


def _fee(maker: str, taker: str) -> FeeQuote:
    return FeeQuote(D(maker), D(taker), "test")


def _direction(eligibility: str = "ELIGIBLE", *, underlying: str = "NVDA",
               long_ex: str = "arcus", long_sym: str = "NVDA-USD",
               short_ex: str = "entropy", short_sym: str = "io:NVDA") -> dict:
    return {
        "pair": f"{long_ex}_{short_ex}", "underlying": underlying, "eligibility": eligibility,
        "direction": f"long_{long_ex}_short_{short_ex}",
        "long_exchange": long_ex, "long_symbol": long_sym,
        "short_exchange": short_ex, "short_symbol": short_sym,
    }


def _rank(direction: dict, books: dict, fees: dict, *, classes: dict | None = None,
          now_ms: int = NOW, notional: Decimal = NOTIONAL) -> dict:
    rows = rank_directions(
        directions=[direction], books=books, fees=fees, asset_classes=classes or {},
        now_ms=now_ms, notional=notional, max_divergence_bps=DIVERGENCE, min_net_bps=MIN_NET)
    assert len(rows) == 1
    return rows[0]


def test_depth_vwap_walks_past_the_first_level() -> None:
    asks = (_lvl("100", "0.2"), _lvl("101", "1"))
    bids = (_lvl("102", "10"),)
    base = Decimal("0.2") + Decimal(30) / Decimal(101)
    buy_vwap = Decimal(50) / base
    row = _rank(
        _direction(),
        {("arcus", "NVDA-USD"): ((_lvl("99"),), asks), ("entropy", "io:NVDA"): (bids, (_lvl("103"),))},
        {("arcus", "NVDA-USD"): _fee("1.5", "4.5"), ("entropy", "io:NVDA"): _fee("0.30", "0.90")},
    )
    assert row["exec_spread_bps"] == gross_spread_bps(buy_vwap, Decimal(102))
    assert row["buy_vwap"] == dstr(buy_vwap)
    assert row["base_qty"] == dstr(base)
    assert row["status"] == ACTIONABLE
    assert row["reject_reasons"] == []
    assert D(row["net_spread_bps"]) > MIN_NET


def test_thin_book_is_insufficient_depth() -> None:
    row = _rank(
        _direction(),
        {("arcus", "NVDA-USD"): _book("99", "100", "0.01"), ("entropy", "io:NVDA"): _book("101", "102", "10")},
        {("arcus", "NVDA-USD"): _fee("1.5", "4.5"), ("entropy", "io:NVDA"): _fee("0.30", "0.90")},
    )
    assert INSUFFICIENT_DEPTH in row["reject_reasons"]
    assert row["exec_spread_bps"] is None
    assert row["net_spread_bps"] is None
    assert row["status"] == FILTERED


def test_qnt_sized_divergence_is_rejected() -> None:
    row = _rank(
        _direction("WATCH_ONLY", underlying="QNT", long_sym="QNT-USD", short_ex="lighter", short_sym="QNT"),
        {("arcus", "QNT-USD"): _book("50.42", "50.56"), ("lighter", "QNT"): _book("123.091", "123.420")},
        {("arcus", "QNT-USD"): _fee("1.5", "4.5")},
    )
    assert SUSPECTED_ASSET_MISMATCH in row["reject_reasons"]
    assert WATCH_ONLY_UNVERIFIED in row["reject_reasons"]
    assert FEE_UNKNOWN in row["reject_reasons"]
    assert row["status"] == FILTERED
    assert row["total_cost_bps"] is None
    assert row["fees"]["short"]["taker_bps"] is None
    assert row["fees"]["short"]["maker_bps"] is None


def test_unknown_fee_is_not_stored_as_zero() -> None:
    markets = fees_from_arcus_markets({"markets": [
        {"marketDisplayName": "NVDA-USD", "effectiveMakerFeePpm": 0, "effectiveTakerFeePpm": 225},
        {"marketDisplayName": "FOO-USD", "effectiveMakerFeePpm": 150},
    ]})
    assert markets["NVDA-USD"].maker_bps == Decimal(0)
    assert markets["NVDA-USD"].taker_bps == Decimal("2.25")
    assert markets["FOO-USD"].taker_bps is None
    meta = fees_from_entropy_meta([{"universe": [
        {"name": "io:NVDA", "deployerFeeScale": "1", "growthMode": "enabled"},
        {"name": "io:TSLA"},
    ]}])
    assert meta["io:NVDA"].maker_bps == Decimal("0.30")
    assert meta["io:NVDA"].taker_bps == Decimal("0.90")
    assert meta["io:TSLA"].maker_bps is None and meta["io:TSLA"].taker_bps is None

    row = _rank(
        _direction(),
        {("arcus", "NVDA-USD"): _book("99.9", "100"), ("entropy", "io:NVDA"): _book("101", "101.1")},
        {("arcus", "NVDA-USD"): markets["NVDA-USD"], ("entropy", "io:NVDA"): meta["io:TSLA"]},
    )
    assert FEE_UNKNOWN in row["reject_reasons"]
    assert row["total_cost_bps"] is None
    assert row["net_spread_bps"] is None
    assert row["fees"]["short"]["maker_bps"] is None
    assert row["status"] == FILTERED


def test_published_zero_maker_still_ranks_when_the_taker_rate_is_known() -> None:
    row = _rank(
        _direction(),
        {("arcus", "NVDA-USD"): _book("99.9", "100"), ("entropy", "io:NVDA"): _book("101", "101.1")},
        {("arcus", "NVDA-USD"): FeeQuote(Decimal(0), Decimal("2.25"), "ppm 0/225"),
         ("entropy", "io:NVDA"): _fee("0.30", "0.90")},
        classes={("arcus", "NVDA-USD"): "equity", ("entropy", "io:NVDA"): "equity"},
    )
    assert FEE_UNKNOWN not in row["reject_reasons"]
    assert row["fees"]["long"]["maker_bps"] == "0"
    assert row["total_cost_bps"] == dstr((Decimal("2.25") + Decimal("0.90")) * 2)
    assert row["status"] == ACTIONABLE
    assert row["session"] == US_REGULAR


def test_net_below_the_minimum_is_filtered() -> None:
    row = _rank(
        _direction(),
        {("arcus", "NVDA-USD"): _book("99.99", "100"), ("entropy", "io:NVDA"): _book("100.01", "100.02")},
        {("arcus", "NVDA-USD"): _fee("1.5", "4.5"), ("entropy", "io:NVDA"): _fee("1.5", "4.5")},
    )
    assert row["status"] == FILTERED
    assert row["reject_reasons"] == [NET_SPREAD_BELOW_MIN]
    assert D(row["net_spread_bps"]) <= MIN_NET


def test_watch_only_cannot_become_actionable() -> None:
    row = _rank(
        _direction("WATCH_ONLY"),
        {("arcus", "NVDA-USD"): _book("99.9", "100"), ("entropy", "io:NVDA"): _book("101", "101.1")},
        {("arcus", "NVDA-USD"): _fee("1.5", "4.5"), ("entropy", "io:NVDA"): _fee("0.30", "0.90")},
    )
    assert row["status"] == FILTERED
    assert WATCH_ONLY_UNVERIFIED in row["reject_reasons"]
    assert row["net_spread_bps"] is not None


def test_us_session_follows_eastern_weekdays() -> None:
    assert session_for_class("equity", 1797260400000) == US_REGULAR
    assert session_for_class("index", 1797258600000) == US_REGULAR          # Monday 14:30 UTC = 09:30 EST
    assert session_for_class("equity", 1797282000000) == US_EXTENDED_OR_CLOSED  # Monday 21:00 UTC = 16:00 EST
    assert session_for_class("equity", 1797253200000) == US_EXTENDED_OR_CLOSED  # Monday 13:00 UTC = 08:00 EST
    assert session_for_class("equity", 1797174000000) == US_EXTENDED_OR_CLOSED  # Sunday
    assert session_for_class("equity", 1784037600000) == US_REGULAR          # Tuesday 14:00 UTC = 10:00 EDT
    assert session_for_class("index", 1784030400000) == US_EXTENDED_OR_CLOSED  # Tuesday 12:00 UTC = 08:00 EDT
    assert session_for_class("equity", 1793631600000) == US_REGULAR          # Monday 2 Nov 2026, after DST ends
    assert session_for_class("crypto", 1797174000000) == CRYPTO_24_7
    assert session_for_class("UNKNOWN", NOW) == SESSION_UNKNOWN
    assert session_for_class(None, NOW) == SESSION_UNKNOWN
    report = build_opportunity_report(
        directions=[_direction()], books={
            ("arcus", "NVDA-USD"): _book("99.9", "100"), ("entropy", "io:NVDA"): _book("101", "101.1")},
        fees={("arcus", "NVDA-USD"): _fee("1.5", "4.5"), ("entropy", "io:NVDA"): _fee("0.30", "0.90")},
        asset_classes={}, now_ms=NOW, fetched_at_utc="2026-12-14T15:00:00.000Z",
        notional=NOTIONAL, max_divergence_bps=DIVERGENCE, min_net_bps=MIN_NET)
    assert report["funnel"]["actionable"] == 1
    assert report["top_candidates"][0]["session"] == SESSION_UNKNOWN
    assert report["read_only"] is True
