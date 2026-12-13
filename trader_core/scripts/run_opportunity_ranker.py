"""Rank Phase 14 directions with public depth and published fees. No credentials and no orders.

  uv run python scripts/run_opportunity_ranker.py --notional-usd 50

Reads ``reports/phase14_market_scan.json`` for the candidate directions and
``reports/phase13_canonical_universe.json`` for asset class. Fetches public L2 books
and the Arcus / Entropy fee fields, then writes ``reports/phase15_opportunities.json``
(gitignored).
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
from trader_core.dec import D  # noqa: E402
from trader_core.live_transport import fetch_depth_books, fetch_market_universe_bodies  # noqa: E402
from trader_core.opportunity_ranker import (  # noqa: E402
    LIGHTER_FEE, UNKNOWN_FEE, build_opportunity_report, fees_from_arcus_markets, fees_from_entropy_meta,
    parse_depth, render_text,
)
from trader_core.universe_scanner import lighter_market_id  # noqa: E402

DEFAULT_SCAN = ROOT / "reports" / "phase14_market_scan.json"
DEFAULT_UNIVERSE = ROOT / "reports" / "phase13_canonical_universe.json"
DEFAULT_OUT = ROOT / "reports" / "phase15_opportunities.json"
DEPTH_LEVELS = 20


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _classes(canonical: dict | None) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    if not canonical:
        return out
    for row in canonical.get("instruments") or []:
        exchange, symbol = row.get("exchange"), row.get("exchange_symbol")
        if exchange and symbol:
            out[(str(exchange), str(symbol))] = str(row.get("asset_class") or "UNKNOWN")
    return out


async def _load_market(directions: list[dict], clock: SystemClock):
    bodies = await fetch_market_universe_bodies(clock)
    arcus_fees = fees_from_arcus_markets(None if bodies.arcus.error else bodies.arcus.body)
    entropy_fees = fees_from_entropy_meta(None if bodies.entropy_meta.error else bodies.entropy_meta.body)
    targets = []
    seen: set[tuple[str, str]] = set()
    for row in directions:
        for exchange, symbol in (
                (row["long_exchange"], row["long_symbol"]), (row["short_exchange"], row["short_symbol"])):
            if (exchange, symbol) not in seen:
                seen.add((exchange, symbol))
                targets.append((exchange, symbol))
    details_body = None if bodies.lighter.error else bodies.lighter.body
    jobs: list[tuple[str, str, int | None]] = []
    missing: dict[tuple[str, str], str] = {}
    for exchange, symbol in targets:
        market_id = None
        if exchange == "lighter":
            if details_body is None:
                missing[(exchange, symbol)] = bodies.lighter.error or "orderBookDetails unavailable"
                continue
            market_id = lighter_market_id(details_body, symbol)
            if market_id is None:
                missing[(exchange, symbol)] = f"{symbol} not in orderBookDetails"
                continue
        jobs.append((exchange, symbol, market_id))
    fetched = await fetch_depth_books(clock, tuple(jobs), DEPTH_LEVELS) if jobs else ()
    books: dict[tuple[str, str], tuple] = {}
    fees: dict[tuple[str, str], object] = {}
    for exchange, symbol in targets:
        if exchange == "arcus":
            fees[(exchange, symbol)] = arcus_fees.get(symbol, UNKNOWN_FEE)
        elif exchange == "entropy":
            fees[(exchange, symbol)] = entropy_fees.get(symbol, UNKNOWN_FEE)
        else:
            fees[(exchange, symbol)] = LIGHTER_FEE
    for item in fetched:
        bids, asks, _error = parse_depth(item.exchange, item.body) if item.error is None else ((), (), item.error)
        books[(item.exchange, item.symbol)] = (bids, asks)
    for key in missing:
        books[key] = ((), ())
    return books, fees


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scan", default=str(DEFAULT_SCAN), help="Phase 14 market-scan JSON")
    parser.add_argument("--universe", default=str(DEFAULT_UNIVERSE), help="Phase 13 canonical JSON")
    parser.add_argument("--notional-usd", default="50")
    parser.add_argument("--max-price-divergence-bps", default="500", dest="max_divergence_bps")
    parser.add_argument("--min-net-bps", default="0", dest="min_net_bps")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args(argv)
    scan_path, out = Path(args.scan), Path(args.out)
    if not scan_path.is_file():
        print(f"missing phase 14 scan: {scan_path}", file=sys.stderr)
        return 1
    try:
        notional, divergence, min_net = D(args.notional_usd), D(args.max_divergence_bps), D(args.min_net_bps)
    except (TypeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    scan = _load(scan_path)
    directions = scan.get("spreads")
    if not isinstance(directions, list):
        print("phase 14 scan has no spreads", file=sys.stderr)
        return 1
    universe_path = Path(args.universe)
    canonical = _load(universe_path) if universe_path.is_file() else None
    if canonical is None:
        print(f"phase 13 snapshot missing, session labels stay unknown: {universe_path}", file=sys.stderr)
    clock = SystemClock()
    try:
        books, fees = asyncio.run(_load_market(directions, clock))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    report = build_opportunity_report(
        directions=directions, books=books, fees=fees, asset_classes=_classes(canonical),
        now_ms=clock.now_ms(), fetched_at_utc=utc_iso(clock.now_ms()), notional=notional,
        max_divergence_bps=divergence, min_net_bps=min_net)
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
