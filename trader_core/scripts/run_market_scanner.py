"""One read-only full-market top-of-book scan. No credentials and no orders.

  uv run python scripts/run_market_scanner.py --pair all
  uv run python scripts/run_market_scanner.py --pair arcus-lighter --limit 10 --max-stale-ms 5000

Reads ``reports/phase13_canonical_universe.json``. Writes ``reports/phase14_market_scan.json``
(gitignored). Public books only: Arcus BBO, Entropy l2Book, Lighter orderBookOrders.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.clock import SystemClock, utc_iso  # noqa: E402
from trader_core.live_transport import fetch_lighter_order_book_details, fetch_scan_books  # noqa: E402
from trader_core.universe_scanner import (  # noqa: E402
    book_targets, build_scan_report, lighter_market_id, quote_from_fetch, render_text, select_listing_pairs,
)

DEFAULT_UNIVERSE = ROOT / "reports" / "phase13_canonical_universe.json"
DEFAULT_OUT = ROOT / "reports" / "phase14_market_scan.json"


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


async def _quotes(canonical: dict, pair: str, limit: int, max_stale_ms: int, clock: SystemClock) -> dict:
    pairs = select_listing_pairs(canonical, pair, limit)
    targets = book_targets(pairs)
    details = None
    if any(exchange == "lighter" for exchange, _symbol in targets):
        details = await fetch_lighter_order_book_details()
    jobs: list[tuple[str, str, int | None]] = []
    skipped: dict[tuple[str, str], str] = {}
    for exchange, symbol in targets:
        market_id = None
        if exchange == "lighter":
            if details is None or details.error or details.body is None:
                skipped[(exchange, symbol)] = details.error if details and details.error else "orderBookDetails unavailable"
                continue
            market_id = lighter_market_id(details.body, symbol)
            if market_id is None:
                skipped[(exchange, symbol)] = f"{symbol} not in orderBookDetails"
                continue
        jobs.append((exchange, symbol, market_id))
    fetched = await fetch_scan_books(clock, tuple(jobs)) if jobs else ()
    quotes: dict[tuple[str, str], dict] = {}
    for item in fetched:
        quotes[(item.exchange, item.symbol)] = quote_from_fetch(
            exchange=item.exchange, symbol=item.symbol, body=item.body, error=item.error,
            recv_ms=item.recv_ms, source_url=item.source_url, max_stale_ms=max_stale_ms)
    for key, error in skipped.items():
        quotes[key] = quote_from_fetch(
            exchange=key[0], symbol=key[1], body=None, error=error, recv_ms=clock.now_ms(),
            source_url="", max_stale_ms=max_stale_ms)
    return quotes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE), help="Phase 13 canonical JSON")
    parser.add_argument("--previous", default="", help="older Phase 12 or Phase 13 snapshot; omit for a baseline")
    parser.add_argument("--pair", default="all", choices=("arcus-lighter", "arcus-entropy", "entropy-lighter", "all"))
    parser.add_argument("--limit", type=int, default=0, help="max listing pairs; 0 scans every selected pair")
    parser.add_argument("--max-stale-ms", type=int, default=5_000, dest="max_stale_ms")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args(argv)
    universe_path, out = Path(args.universe), Path(args.out)
    if not universe_path.is_file():
        print(f"missing phase 13 snapshot: {universe_path}", file=sys.stderr)
        return 1
    if args.limit < 0 or args.max_stale_ms < 0:
        print("limit and max-stale-ms must be >= 0", file=sys.stderr)
        return 1
    previous = None
    if args.previous:
        previous_path = Path(args.previous)
        if not previous_path.is_file():
            print(f"missing previous snapshot: {previous_path}", file=sys.stderr)
            return 1
        previous = _load(previous_path)
    canonical = _load(universe_path)
    clock = SystemClock()
    try:
        quotes = asyncio.run(_quotes(canonical, args.pair, args.limit, args.max_stale_ms, clock))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    report = build_scan_report(
        canonical=canonical, previous=previous, pair=args.pair, limit=args.limit, quotes=quotes,
        max_stale_ms=args.max_stale_ms, fetched_at_utc=utc_iso(clock.now_ms()))
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
