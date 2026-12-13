"""Phase 14 read-only universe diff and top-of-book scan.

Pure. No network and no credentials. Book bodies are parsed here; fetching them is the transport's job.

A listing is identified by ``(exchange, exchange_symbol)``. With no previous snapshot the diff is a
baseline. Otherwise the diff reports listings that appeared, disappeared, or changed ``trading_status``.

Book quality is one of ``OK``, ``STALE``, ``EMPTY_BOOK``, ``CROSSED_BOOK``, ``FETCH_ERROR``.
``STALE`` means an exchange timestamp is present and ``now_ms - exchange_ts_ms > max_stale_ms``.
A book with no exchange timestamp is not marked ``STALE``. Arcus ``timestamp`` is epoch microseconds
(official BBO schema). Entropy ``l2Book.time`` is epoch milliseconds. Lighter ``orderBookOrders``
publishes no exchange timestamp.

Gross spread is the bid/ask cross in basis points, and only when both books are ``OK``:

    (sell_bid - buy_ask) / ((sell_bid + buy_ask) / 2) * 10000

Fees are not included. ``INCOMPATIBLE`` pairs are not scanned.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from trader_core.canonical_mapping import ELIGIBLE, PRINT_ORDER, WATCH_ONLY
from trader_core.dec import TWO, ZERO, D, bps_of, dstr
from trader_core.lighter_rest import market_spec_for_symbol, parse_order_book_details, parse_order_book_top

OK = "OK"
STALE = "STALE"
EMPTY_BOOK = "EMPTY_BOOK"
CROSSED_BOOK = "CROSSED_BOOK"
FETCH_ERROR = "FETCH_ERROR"
QUALITIES = (OK, STALE, EMPTY_BOOK, CROSSED_BOOK, FETCH_ERROR)
_QUALITY_RANK = {FETCH_ERROR: 0, EMPTY_BOOK: 1, CROSSED_BOOK: 2, STALE: 3, OK: 4}
SCANNABLE = frozenset({ELIGIBLE, WATCH_ONLY})
PAIR_CLI = {
    "arcus-lighter": ("arcus_lighter",),
    "arcus-entropy": ("arcus_entropy",),
    "entropy-lighter": ("entropy_lighter",),
    "all": PRINT_ORDER,
}
VENUES = ("arcus", "entropy", "lighter")
# Epoch unit boundaries. 10**14 is year 5138 in milliseconds and year 1973 in microseconds.
_US_MIN = 100_000_000_000_000
_MS_MIN = 100_000_000_000
_S_MIN = 1_000_000_000
TOP_N = 15

POLICY = (
    "INCOMPATIBLE pairs are skipped. ELIGIBLE and WATCH_ONLY pairs are scanned in both directions.",
    "Gross spread is the top-of-book bid/ask cross in bps. Fees are not included and are not estimated.",
    "STALE requires an exchange timestamp older than max_stale_ms versus the observation clock.",
    "A missing exchange timestamp is not treated as STALE.",
    "Arcus BBO timestamp is epoch microseconds. Entropy l2Book time is epoch milliseconds.",
    "Lighter orderBookOrders has no exchange timestamp.",
    "EMPTY_BOOK means a side has no positive bid or no positive ask. CROSSED_BOOK means bid >= ask.",
)


def listing_index(doc: Mapping[str, Any]) -> dict[tuple[str, str], str]:
    """``(exchange, exchange_symbol) -> trading_status`` from a Phase 12 or Phase 13 snapshot."""
    rows = doc.get("instruments")
    if rows is None:
        rows = doc.get("markets")
    if not isinstance(rows, list):
        raise ValueError("snapshot has neither instruments nor markets")
    out: dict[tuple[str, str], str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        exchange, symbol = str(row.get("exchange") or ""), str(row.get("exchange_symbol") or "")
        if not exchange or not symbol:
            continue
        out[(exchange, symbol)] = str(row.get("trading_status") or "")
    return out


def diff_snapshots(previous: Mapping[str, Any] | None, current: Mapping[str, Any]) -> dict[str, Any]:
    """Added, removed, and trading-status changes. ``previous is None`` is an explicit baseline."""
    if previous is None:
        return {
            "mode": "baseline", "added": 0, "removed": 0, "status_changed": 0,
            "added_rows": [], "removed_rows": [], "status_changes": [],
        }
    old, new = listing_index(previous), listing_index(current)
    added = [
        {"exchange": key[0], "exchange_symbol": key[1], "trading_status": new[key]}
        for key in sorted(set(new) - set(old))
    ]
    removed = [
        {"exchange": key[0], "exchange_symbol": key[1], "trading_status": old[key]}
        for key in sorted(set(old) - set(new))
    ]
    changed = []
    for key in sorted(set(old) & set(new)):
        if old[key] != new[key]:
            changed.append({
                "exchange": key[0], "exchange_symbol": key[1],
                "old_status": old[key], "new_status": new[key],
            })
    return {
        "mode": "diff",
        "added": len(added), "removed": len(removed), "status_changed": len(changed),
        "added_rows": added, "removed_rows": removed, "status_changes": changed,
    }


def select_listing_pairs(canonical: Mapping[str, Any], pair: str, limit: int) -> list[dict[str, Any]]:
    """ELIGIBLE and WATCH_ONLY listing pairs for ``--pair``. ``limit`` 0 keeps every selected pair."""
    if pair not in PAIR_CLI:
        raise ValueError(f"unknown pair {pair!r}")
    if limit < 0:
        raise ValueError("limit must be >= 0")
    hedge = canonical.get("hedge_pairs")
    if not isinstance(hedge, Mapping):
        raise ValueError("canonical snapshot has no hedge_pairs")
    chosen: list[dict[str, Any]] = []
    for key in PAIR_CLI[pair]:
        group = hedge.get(key) or {}
        for item in group.get("pairs") or []:
            if item.get("eligibility") not in SCANNABLE:
                continue
            chosen.append({
                "pair": key,
                "underlying": item["underlying"],
                "eligibility": item["eligibility"],
                "a": item["a"],
                "b": item["b"],
                "directions": item["directions"],
            })
    chosen.sort(key=lambda item: (
        item["pair"], item["underlying"], item["a"]["exchange_symbol"], item["b"]["exchange_symbol"]))
    return chosen[:limit] if limit else chosen


def book_targets(pairs: list[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """Unique ``(exchange, exchange_symbol)`` legs, first-seen order."""
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for pair in pairs:
        for leg in ("a", "b"):
            key = (pair[leg]["exchange"], pair[leg]["exchange_symbol"])
            if key not in seen:
                seen.add(key)
                out.append(key)
    return out


def lighter_market_id(details_body: Any, symbol: str) -> int | None:
    """Market id from a public ``orderBookDetails`` body. ``None`` when the symbol is absent."""
    try:
        specs = parse_order_book_details(details_body)
        return market_spec_for_symbol(specs, symbol).market_id
    except (KeyError, TypeError, ValueError):
        return None


def _as_epoch_int(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, Decimal) and raw.is_finite() and raw == raw.to_integral_value():
        return int(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            return int(text)
    return None


def exchange_ts_to_ms(raw: Any) -> int | None:
    """Normalize an exchange epoch to milliseconds. ``None`` when the field is absent or unusable."""
    value = _as_epoch_int(raw)
    if value is None or value <= 0:
        return None
    if value >= _US_MIN:
        return value // 1_000
    if value >= _MS_MIN:
        return value
    if value >= _S_MIN:
        return value * 1_000
    return None


def _price(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return D(raw)
    except (TypeError, ValueError):
        return None


def _nested_price(row: Any, key: str) -> Decimal | None:
    if not isinstance(row, Mapping):
        return None
    return _price(row.get(key))


def _best_level(levels: Any, *, bid: bool) -> Decimal | None:
    if not isinstance(levels, list):
        return None
    best: Decimal | None = None
    for row in levels:
        if not isinstance(row, Mapping):
            continue
        px = _price(row.get("px"))
        if px is None or px <= ZERO:
            continue
        size = row.get("sz")
        if size is not None:
            sz = _price(size)
            if sz is None or sz <= ZERO:
                continue
        if best is None or (bid and px > best) or (not bid and px < best):
            best = px
    return best


def parse_arcus_bbo(body: Any) -> tuple[Decimal | None, Decimal | None, int | None, str | None]:
    """``(bid, ask, exchange_ts_ms, error)`` from official ``GET /v1/bbo/{market}``."""
    if not isinstance(body, Mapping):
        return None, None, None, "arcus bbo body is not an object"
    return (
        _nested_price(body.get("bestBid"), "price"),
        _nested_price(body.get("bestAsk"), "price"),
        exchange_ts_to_ms(body.get("timestamp")),
        None,
    )


def parse_entropy_l2(body: Any) -> tuple[Decimal | None, Decimal | None, int | None, str | None]:
    """``(bid, ask, exchange_ts_ms, error)`` from official ``info`` ``l2Book``."""
    if not isinstance(body, Mapping):
        return None, None, None, "l2Book body is not an object"
    levels = body.get("levels")
    bid = ask = None
    if isinstance(levels, list) and len(levels) == 2:
        bid = _best_level(levels[0], bid=True)
        ask = _best_level(levels[1], bid=False)
    return bid, ask, exchange_ts_to_ms(body.get("time")), None


def parse_lighter_orders(body: Any) -> tuple[Decimal | None, Decimal | None, int | None, str | None]:
    """``(bid, ask, exchange_ts_ms, error)`` from official ``GET /api/v1/orderBookOrders``."""
    if isinstance(body, Mapping):
        code = body.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and code != 200:
            return None, None, None, f"orderBookOrders code {code}"
    try:
        bid, ask = parse_order_book_top(body)
    except (TypeError, ValueError) as exc:
        return None, None, None, str(exc)
    return bid, ask, None, None


def parse_top(exchange: str, body: Any) -> tuple[Decimal | None, Decimal | None, int | None, str | None]:
    if exchange == "arcus":
        return parse_arcus_bbo(body)
    if exchange == "entropy":
        return parse_entropy_l2(body)
    if exchange == "lighter":
        return parse_lighter_orders(body)
    return None, None, None, f"unknown exchange {exchange}"


def book_quality(*, bid: Decimal | None, ask: Decimal | None, exchange_ts_ms: int | None,
                 now_ms: int, max_stale_ms: int) -> str:
    """Structural failures outrank staleness. A missing timestamp is not ``STALE``."""
    if max_stale_ms < 0:
        raise ValueError("max_stale_ms must be >= 0")
    if bid is None or ask is None or bid <= ZERO or ask <= ZERO:
        return EMPTY_BOOK
    if bid >= ask:
        return CROSSED_BOOK
    if exchange_ts_ms is not None and now_ms - exchange_ts_ms > max_stale_ms:
        return STALE
    return OK


def gross_spread_bps(buy_ask: Decimal, sell_bid: Decimal) -> str:
    """Bid/ask cross versus the average of the two top prices, in bps. Fees are not applied."""
    if buy_ask <= ZERO or sell_bid <= ZERO:
        raise ValueError("gross spread prices must be positive")
    ref = (sell_bid + buy_ask) / TWO
    return dstr(bps_of(sell_bid - buy_ask, ref)) or "0"


def combined_quality(left: str, right: str) -> str:
    return left if _QUALITY_RANK[left] <= _QUALITY_RANK[right] else right


def quote_from_fetch(*, exchange: str, symbol: str, body: Any, error: str | None, recv_ms: int,
                     source_url: str, max_stale_ms: int) -> dict[str, Any]:
    """One fetched book. ``recv_ms`` is the observation clock for staleness."""
    if error:
        return _quote(exchange, symbol, FETCH_ERROR, None, None, None, recv_ms, source_url, error)
    bid, ask, exchange_ts_ms, parse_error = parse_top(exchange, body)
    if parse_error:
        return _quote(exchange, symbol, FETCH_ERROR, None, None, None, recv_ms, source_url, parse_error)
    quality = book_quality(
        bid=bid, ask=ask, exchange_ts_ms=exchange_ts_ms, now_ms=recv_ms, max_stale_ms=max_stale_ms)
    return _quote(exchange, symbol, quality, bid, ask, exchange_ts_ms, recv_ms, source_url, None)


def _quote(exchange: str, symbol: str, quality: str, bid: Decimal | None, ask: Decimal | None,
           exchange_ts_ms: int | None, recv_ms: int, source_url: str, error: str | None) -> dict[str, Any]:
    age = None if exchange_ts_ms is None else recv_ms - exchange_ts_ms
    return {
        "exchange": exchange, "symbol": symbol, "quality": quality,
        "bid": bid, "ask": ask, "exchange_ts_ms": exchange_ts_ms, "age_ms": age,
        "timestamp_source": "exchange" if exchange_ts_ms is not None else "absent",
        "recv_ms": recv_ms, "source_url": source_url, "error": error,
    }


def _public_quote(quote: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "exchange": quote["exchange"], "symbol": quote["symbol"], "quality": quote["quality"],
        "bid": dstr(quote["bid"]), "ask": dstr(quote["ask"]),
        "exchange_ts_ms": quote["exchange_ts_ms"], "age_ms": quote["age_ms"],
        "timestamp_source": quote["timestamp_source"], "recv_ms": quote["recv_ms"],
        "source_url": quote["source_url"], "error": quote["error"],
    }


def health_counts(quotes: Mapping[tuple[str, str], Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    counts = {venue: {quality: 0 for quality in QUALITIES} for venue in VENUES}
    for (exchange, _symbol), quote in quotes.items():
        bucket = counts.get(exchange)
        if bucket is not None and quote["quality"] in bucket:
            bucket[quote["quality"]] += 1
    return counts


def spread_rows(pairs: list[Mapping[str, Any]],
                quotes: Mapping[tuple[str, str], Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One row per direction. Gross bps is set only when both books are ``OK``."""
    rows: list[dict[str, Any]] = []
    for pair in pairs:
        for direction in pair["directions"]:
            long_key = (direction["long_exchange"], direction["long_symbol"])
            short_key = (direction["short_exchange"], direction["short_symbol"])
            long_q = quotes.get(long_key)
            short_q = quotes.get(short_key)
            long_quality = long_q["quality"] if long_q else FETCH_ERROR
            short_quality = short_q["quality"] if short_q else FETCH_ERROR
            quality = combined_quality(long_quality, short_quality)
            gross = None
            if long_quality == OK and short_quality == OK and long_q is not None and short_q is not None:
                gross = gross_spread_bps(long_q["ask"], short_q["bid"])
            rows.append({
                "pair": pair["pair"],
                "underlying": pair["underlying"],
                "eligibility": direction["eligibility"],
                "direction": direction["direction"],
                "long_exchange": direction["long_exchange"],
                "long_symbol": direction["long_symbol"],
                "short_exchange": direction["short_exchange"],
                "short_symbol": direction["short_symbol"],
                "gross_spread_bps": gross,
                "book_quality": quality,
                "long_quality": long_quality,
                "short_quality": short_quality,
                "fees_included": False,
            })
    return rows


def top_spreads(rows: list[Mapping[str, Any]], n: int = TOP_N) -> list[dict[str, Any]]:
    """Highest gross cross first. Rows without a spread are omitted."""
    valid = [dict(row) for row in rows if row.get("gross_spread_bps") is not None]
    valid.sort(key=lambda row: (row["pair"], row["underlying"], row["direction"]))
    valid.sort(key=lambda row: D(row["gross_spread_bps"]), reverse=True)
    return valid[:n]


def build_scan_report(*, canonical: Mapping[str, Any], previous: Mapping[str, Any] | None, pair: str,
                      limit: int, quotes: Mapping[tuple[str, str], Mapping[str, Any]], max_stale_ms: int,
                      fetched_at_utc: str) -> dict[str, Any]:
    pairs = select_listing_pairs(canonical, pair, limit)
    rows = spread_rows(pairs, quotes)
    ranked = top_spreads(rows)
    books = [_public_quote(quotes[key]) for key in sorted(quotes)]
    return {
        "schema": 1,
        "phase": 14,
        "read_only": True,
        "fetched_at_utc": fetched_at_utc,
        "pair": pair,
        "limit": limit,
        "max_stale_ms": max_stale_ms,
        "fees_included": False,
        "policy": list(POLICY),
        "universe_change": diff_snapshots(previous, canonical),
        "scanned_listing_pairs": len(pairs),
        "book_health": health_counts(quotes),
        "books": books,
        "spreads": rows,
        "top_spreads": ranked,
    }


def render_text(report: Mapping[str, Any]) -> str:
    change = report["universe_change"]
    lines = [
        f"phase14 market scan  pair={report['pair']}  listing_pairs={report['scanned_listing_pairs']}"
        f"  max_stale_ms={report['max_stale_ms']}  fees_included=false",
    ]
    if change["mode"] == "baseline":
        lines.append("universe change: baseline (no previous snapshot)")
    else:
        lines.append(
            "universe change: "
            f"added={change['added']} removed={change['removed']} status_changed={change['status_changed']}")
    lines.append("book health:")
    for venue in VENUES:
        counts = report["book_health"][venue]
        lines.append(
            f"  {venue}: OK={counts[OK]} STALE={counts[STALE]} EMPTY_BOOK={counts[EMPTY_BOOK]}"
            f" CROSSED_BOOK={counts[CROSSED_BOOK]} FETCH_ERROR={counts[FETCH_ERROR]}")
    lines.append("top 15 gross spreads (fees not included):")
    lines.append(
        f"{'pair':<16} {'underlying':<12} {'eligibility':<12} {'direction':<28}"
        f" {'gross_spread_bps':>18} book_quality")
    top = report["top_spreads"]
    if not top:
        lines.append("(none: no pair with both books OK)")
    for row in top:
        lines.append(
            f"{row['pair']:<16} {row['underlying']:<12} {row['eligibility']:<12} {row['direction']:<28}"
            f" {row['gross_spread_bps']:>18} {row['book_quality']}")
    return "\n".join(lines) + "\n"
