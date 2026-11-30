"""Startup spec check / config refresh against the three venues' PUBLIC REST (read-only, no keys).

  uv run python scripts/sync_registry.py              # check config/instruments.json vs live; exit 1 on CRITICAL
  uv run python scripts/sync_registry.py --write      # rebuild config/instruments.json from live REST
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.clock import SystemClock  # noqa: E402
from trader_core.instruments import DEFAULT_UNIVERSE  # noqa: E402
from trader_core.live_transport import fetch_spec_bodies  # noqa: E402
from trader_core.registry_sync import (RegistrySyncError, build_config, compare, ensure_consistent, load_config,  # noqa: E402
                                       parse_all, registry_from_config)

DEFAULT_CONFIG = ROOT / "config" / "instruments.json"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--write", action="store_true", help="rebuild the config from live REST instead of checking it")
    ap.add_argument("--symbols", default="", help="comma list (default: every configured symbol)")
    args = ap.parse_args()
    clock = SystemClock()
    bodies = asyncio.run(fetch_spec_bodies(clock))
    live = parse_all(bodies.arcus_markets, bodies.hl_meta, bodies.hl_spot_meta, bodies.lighter_order_book_details)
    if args.write:
        doc = build_config(DEFAULT_UNIVERSE, live, bodies.fetched_ms,
                           "live REST: Arcus /v1/markets, HL metaAndAssetCtxs(''/'io') + spotMeta, "
                           "Lighter /api/v1/orderBookDetails")
        Path(args.config).parent.mkdir(parents=True, exist_ok=True)
        Path(args.config).write_text(json.dumps(doc, indent=1) + "\n")
        print(f"wrote {args.config} ({len(doc['instruments'])} instruments, fetched_ms={bodies.fetched_ms})")
    syms = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or None
    reg = registry_from_config(load_config(args.config), symbols=syms)
    report = compare(reg, live, bodies.fetched_ms)
    for f in report.findings:
        print(f"{f.severity.value:8s} {f.canonical_symbol:5s} {f.venue.name:11s} {f.field:14s} "
              f"configured={f.configured} live={f.live} {f.note}")
    print(f"checked {len(report.checked)} listings: {len(report.critical)} CRITICAL, "
          f"{len(report.findings) - len(report.critical)} WARN")
    try:
        ensure_consistent(report)
    except RegistrySyncError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
