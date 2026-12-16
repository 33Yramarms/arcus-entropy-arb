"""Phase 14: universe diff, book-quality gates, and bidirectional gross spread."""
from __future__ import annotations

from decimal import Decimal

from trader_core.dec import dstr
from trader_core.universe_scanner import (
    CROSSED_BOOK, EMPTY_BOOK, FETCH_ERROR, OK, STALE, book_quality, build_scan_report, diff_snapshots,
    exchange_ts_to_ms, gross_spread_bps, quote_from_fetch, select_listing_pairs,
)

NOW = 1_700_000_000_000
MAX_STALE = 5_000


def _listing(exchange: str, symbol: str, status: str) -> dict[str, str]:
    return {"exchange": exchange, "exchange_symbol": symbol, "trading_status": status}


def _leg(exchange: str, symbol: str) -> dict[str, str]:
    return {"exchange": exchange, "exchange_symbol": symbol}


def _direction(name: str, long_ex: str, long_sym: str, short_ex: str, short_sym: str,
               eligibility: str = "WATCH_ONLY") -> dict:
    return {
        "direction": name, "long_exchange": long_ex, "long_symbol": long_sym,
        "short_exchange": short_ex, "short_symbol": short_sym, "eligibility": eligibility,
    }


def _pair(pair: str, underlying: str, eligibility: str, a: dict, b: dict, directions: list) -> dict:
    return {
        "underlying": underlying, "eligibility": eligibility, "a": a, "b": b, "directions": directions,
        "pair_key_unused": pair,
    }


def _canonical() -> dict:
    arcus = _leg("arcus", "NVDA-USD")
    lighter = _leg("lighter", "NVDA")
    entropy = _leg("entropy", "io:NVDA")
    offline = _leg("arcus", "TSLA-USD")
    return {"instruments": [
        _listing("arcus", "NVDA-USD", "ONLINE"),
        _listing("lighter", "NVDA", "active"),
        _listing("entropy", "io:NVDA", "active"),
    ], "hedge_pairs": {
        "arcus_lighter": {"pairs": [
            _pair("arcus_lighter", "NVDA", "WATCH_ONLY", arcus, lighter, [
                _direction("long_arcus_short_lighter", "arcus", "NVDA-USD", "lighter", "NVDA"),
                _direction("short_arcus_long_lighter", "lighter", "NVDA", "arcus", "NVDA-USD"),
            ]),
            _pair("arcus_lighter", "TSLA", "INCOMPATIBLE", offline, _leg("lighter", "TSLA"), []),
        ]},
        "arcus_entropy": {"pairs": [
            _pair("arcus_entropy", "NVDA", "ELIGIBLE", arcus, entropy, [
                _direction("long_arcus_short_entropy", "arcus", "NVDA-USD", "entropy", "io:NVDA", "ELIGIBLE"),
                _direction("short_arcus_long_entropy", "entropy", "io:NVDA", "arcus", "NVDA-USD", "ELIGIBLE"),
            ]),
        ]},
        "entropy_lighter": {"pairs": []},
    }}


def test_snapshot_diff_added_removed_and_status() -> None:
    previous = {"markets": [
        _listing("arcus", "AAA-USD", "ONLINE"),
        _listing("lighter", "BBB", "active"),
        _listing("entropy", "io:CCC", "active"),
    ]}
    current = {"instruments": [
        _listing("arcus", "AAA-USD", "OFFLINE"),
        _listing("entropy", "io:CCC", "active"),
        _listing("lighter", "DDD", "active"),
    ]}
    change = diff_snapshots(previous, current)
    assert change["mode"] == "diff"
    assert change["added"] == 1 and change["added_rows"][0]["exchange_symbol"] == "DDD"
    assert change["removed"] == 1 and change["removed_rows"][0]["exchange_symbol"] == "BBB"
    assert change["status_changed"] == 1
    assert change["status_changes"][0] == {
        "exchange": "arcus", "exchange_symbol": "AAA-USD", "old_status": "ONLINE", "new_status": "OFFLINE",
    }


def test_missing_history_is_baseline() -> None:
    change = diff_snapshots(None, {"instruments": [_listing("arcus", "AAA-USD", "ONLINE")]})
    assert change["mode"] == "baseline"
    assert change["added"] == 0 and change["removed"] == 0 and change["status_changed"] == 0
    assert change["added_rows"] == [] and change["status_changes"] == []


def test_stale_empty_and_crossed_books_are_rejected() -> None:
    fresh = book_quality(bid=Decimal("100"), ask=Decimal("101"), exchange_ts_ms=NOW - 1_000,
                         now_ms=NOW, max_stale_ms=MAX_STALE)
    stale = book_quality(bid=Decimal("100"), ask=Decimal("101"), exchange_ts_ms=NOW - 9_000,
                         now_ms=NOW, max_stale_ms=MAX_STALE)
    missing_ts = book_quality(bid=Decimal("100"), ask=Decimal("101"), exchange_ts_ms=None,
                              now_ms=NOW, max_stale_ms=MAX_STALE)
    empty = book_quality(bid=Decimal("100"), ask=None, exchange_ts_ms=NOW, now_ms=NOW, max_stale_ms=MAX_STALE)
    zero = book_quality(bid=Decimal("0"), ask=Decimal("1"), exchange_ts_ms=NOW, now_ms=NOW, max_stale_ms=MAX_STALE)
    crossed = book_quality(bid=Decimal("101"), ask=Decimal("100"), exchange_ts_ms=NOW, now_ms=NOW, max_stale_ms=MAX_STALE)
    locked = book_quality(bid=Decimal("100"), ask=Decimal("100"), exchange_ts_ms=NOW - 99_000,
                          now_ms=NOW, max_stale_ms=MAX_STALE)
    assert fresh == OK and missing_ts == OK
    assert stale == STALE
    assert empty == EMPTY_BOOK and zero == EMPTY_BOOK
    assert crossed == CROSSED_BOOK and locked == CROSSED_BOOK


def test_exchange_timestamps_keep_their_documented_units() -> None:
    assert exchange_ts_to_ms(1796162019841284) == 1796162019841
    assert exchange_ts_to_ms(1754450974231) == 1754450974231
    assert exchange_ts_to_ms(0) is None
    assert exchange_ts_to_ms(None) is None


def test_bidirectional_gross_spread_and_quality_gates() -> None:
    # Buy A at 101, sell B at 102. The reverse buys B at 103 and sells A at 100.
    long_bps = gross_spread_bps(Decimal("101"), Decimal("102"))
    short_bps = gross_spread_bps(Decimal("103"), Decimal("100"))
    assert long_bps == dstr((Decimal("102") - Decimal("101")) / Decimal("101.5") * Decimal(10_000))
    assert short_bps.startswith("-")
    assert Decimal(long_bps) > 0 and Decimal(short_bps) < 0

    quotes = {
        ("arcus", "NVDA-USD"): quote_from_fetch(
            exchange="arcus", symbol="NVDA-USD",
            body={"bestBid": {"price": "100"}, "bestAsk": {"price": "101"}, "timestamp": NOW * 1_000},
            error=None, recv_ms=NOW, source_url="mem", max_stale_ms=MAX_STALE),
        ("lighter", "NVDA"): quote_from_fetch(
            exchange="lighter", symbol="NVDA",
            body={"code": 200, "bids": [{"price": "102"}], "asks": [{"price": "103"}]},
            error=None, recv_ms=NOW, source_url="mem", max_stale_ms=MAX_STALE),
        ("entropy", "io:NVDA"): quote_from_fetch(
            exchange="entropy", symbol="io:NVDA",
            body={"time": NOW - 9_000, "levels": [[{"px": "100", "sz": "1"}], [{"px": "101", "sz": "1"}]]},
            error=None, recv_ms=NOW, source_url="mem", max_stale_ms=MAX_STALE),
    }
    assert quotes[("arcus", "NVDA-USD")]["quality"] == OK
    assert quotes[("lighter", "NVDA")]["quality"] == OK
    assert quotes[("lighter", "NVDA")]["timestamp_source"] == "absent"
    assert quotes[("entropy", "io:NVDA")]["quality"] == STALE

    report = build_scan_report(
        canonical=_canonical(), previous=None, pair="all", limit=0, quotes=quotes,
        max_stale_ms=MAX_STALE, fetched_at_utc="2026-12-12T00:00:00.000Z")
    assert report["universe_change"]["mode"] == "baseline"
    assert report["fees_included"] is False
    assert report["scanned_listing_pairs"] == 2
    by_dir = {row["direction"]: row for row in report["spreads"]}
    assert set(by_dir) == {
        "long_arcus_short_lighter", "short_arcus_long_lighter",
        "long_arcus_short_entropy", "short_arcus_long_entropy",
    }
    assert by_dir["long_arcus_short_lighter"]["gross_spread_bps"] == long_bps
    assert by_dir["short_arcus_long_lighter"]["gross_spread_bps"] == short_bps
    assert by_dir["long_arcus_short_lighter"]["eligibility"] == "WATCH_ONLY"
    assert by_dir["long_arcus_short_lighter"]["book_quality"] == OK
    assert by_dir["long_arcus_short_entropy"]["gross_spread_bps"] is None
    assert by_dir["long_arcus_short_entropy"]["book_quality"] == STALE
    assert by_dir["long_arcus_short_entropy"]["eligibility"] == "ELIGIBLE"
    assert "TSLA" not in {row["underlying"] for row in report["spreads"]}
    assert all(row["fees_included"] is False for row in report["spreads"])


def test_empty_crossed_and_fetch_error_block_the_spread() -> None:
    arcus_ok = quote_from_fetch(
        exchange="arcus", symbol="NVDA-USD",
        body={"bestBid": {"price": "100"}, "bestAsk": {"price": "101"}, "timestamp": NOW * 1_000},
        error=None, recv_ms=NOW, source_url="mem", max_stale_ms=MAX_STALE)
    empty = quote_from_fetch(
        exchange="lighter", symbol="NVDA",
        body={"code": 200, "bids": [], "asks": [{"price": "103"}]},
        error=None, recv_ms=NOW, source_url="mem", max_stale_ms=MAX_STALE)
    crossed = quote_from_fetch(
        exchange="lighter", symbol="NVDA",
        body={"code": 200, "bids": [{"price": "105"}], "asks": [{"price": "104"}]},
        error=None, recv_ms=NOW, source_url="mem", max_stale_ms=MAX_STALE)
    failed = quote_from_fetch(
        exchange="lighter", symbol="NVDA", body=None, error="429", recv_ms=NOW, source_url="mem",
        max_stale_ms=MAX_STALE)
    assert empty["quality"] == EMPTY_BOOK
    assert crossed["quality"] == CROSSED_BOOK
    assert failed["quality"] == FETCH_ERROR
    for bad in (empty, crossed, failed):
        report = build_scan_report(
            canonical=_canonical(), previous=None, pair="arcus-lighter", limit=0,
            quotes={("arcus", "NVDA-USD"): arcus_ok, ("lighter", "NVDA"): bad},
            max_stale_ms=MAX_STALE, fetched_at_utc="2026-12-12T00:00:00.000Z")
        assert report["spreads"]
        assert all(row["gross_spread_bps"] is None for row in report["spreads"])
        assert report["top_spreads"] == []


def test_limit_keeps_the_first_sorted_pairs() -> None:
    chosen = select_listing_pairs(_canonical(), "all", limit=1)
    assert len(chosen) == 1
    assert chosen[0]["pair"] == "arcus_entropy"
    assert chosen[0]["eligibility"] == "ELIGIBLE"
