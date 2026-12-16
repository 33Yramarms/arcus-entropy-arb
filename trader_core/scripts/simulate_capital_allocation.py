"""Offline simulation of three-venue margin allocation. No credentials and no orders.

  uv run python scripts/simulate_capital_allocation.py --arcus-usd 500 --entropy-usd 500 --lighter-usd 500 --notional-usd 50
  uv run python scripts/simulate_capital_allocation.py --demo-actionable --notional-usd 50

Reads ``reports/phase15_opportunities.json`` unless ``--demo-actionable`` injects a fixed
collision list. Writes ``reports/phase16_capital_allocation.json`` (gitignored).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.capital_allocator import (  # noqa: E402
    VENUES, CapitalConfig, CapitalPool, build_allocation_report, build_demo_candidates,
    candidates_from_phase15, render_text,
)
from trader_core.dec import D  # noqa: E402

DEFAULT_SCAN = ROOT / "reports" / "phase15_opportunities.json"
DEFAULT_OUT = ROOT / "reports" / "phase16_capital_allocation.json"


def _decimal(label: str, text: str):
    try:
        return D(text)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"{label}: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scan", default=str(DEFAULT_SCAN), help="Phase 15 opportunities JSON")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--arcus-usd", default="500")
    parser.add_argument("--entropy-usd", default="500")
    parser.add_argument("--lighter-usd", default="500")
    parser.add_argument("--notional-usd", default="50")
    parser.add_argument("--reserve-ratio", default="0.2")
    parser.add_argument("--max-venue-usd", default="400")
    parser.add_argument("--max-asset-usd", default="50")
    parser.add_argument("--max-concurrent", type=int, default=4)
    parser.add_argument("--demo-actionable", action="store_true",
                        help="inject a fixed set of competing actionable rows")
    args = parser.parse_args(argv)
    notional = _decimal("notional-usd", args.notional_usd)
    ratio = _decimal("reserve-ratio", args.reserve_ratio)
    balances = {
        "arcus": _decimal("arcus-usd", args.arcus_usd),
        "entropy": _decimal("entropy-usd", args.entropy_usd),
        "lighter": _decimal("lighter-usd", args.lighter_usd),
    }
    if args.demo_actionable:
        max_venue = notional * 2
        max_asset = notional
        max_concurrent = 2
        mode = "demo"
    else:
        max_venue = _decimal("max-venue-usd", args.max_venue_usd)
        max_asset = _decimal("max-asset-usd", args.max_asset_usd)
        max_concurrent = args.max_concurrent
        mode = "phase15"
    try:
        config = CapitalConfig(balances, ratio, max_venue, max_asset, max_concurrent)
    except (TypeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    pool = CapitalPool(config)
    if args.demo_actionable:
        candidates = build_demo_candidates(notional, pool.allocatable("arcus"))
    else:
        scan_path = Path(args.scan)
        if not scan_path.is_file():
            print(f"missing phase 15 opportunities: {scan_path}", file=sys.stderr)
            return 1
        try:
            candidates = candidates_from_phase15(json.loads(scan_path.read_text()), notional)
        except (TypeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
    run = pool.allocate(candidates)
    report = build_allocation_report(pool=pool, run=run, mode=mode, notional=notional)
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out = Path(args.out)
    if args.demo_actionable:
        out = out.with_name(out.stem + "_demo" + out.suffix)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    if set(report["venues"]) != set(VENUES):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
