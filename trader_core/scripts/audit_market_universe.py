"""Read-only audit of the public Arcus, Entropy and Lighter market lists.

  uv run python scripts/audit_market_universe.py
  uv run python scripts/audit_market_universe.py --out reports/phase12_universe_audit.json

Entropy is the Hyperliquid HIP-3 dex ``io``. Writes a JSON snapshot under ``reports/``, which is gitignored.
No credentials are read and no orders are sent.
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
from trader_core.live_transport import ENTROPY_DEX, fetch_market_universe_bodies  # noqa: E402
from trader_core.market_universe import VenuePayload, build_audit, render_text  # noqa: E402

DEFAULT_OUT = ROOT / "reports" / "phase12_universe_audit.json"
_EXCHANGES = ("arcus", "entropy", "lighter")


def _payload(body: object) -> VenuePayload:
    return VenuePayload(body.source_url, body.body, body.error)  # type: ignore[attr-defined]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="JSON snapshot path")
    args = parser.parse_args(argv)
    out = Path(args.out)
    bodies = asyncio.run(fetch_market_universe_bodies(SystemClock()))
    report = build_audit(
        fetched_at_utc=utc_iso(bodies.fetched_ms), entropy_dex=ENTROPY_DEX,
        arcus=_payload(bodies.arcus), entropy_meta=_payload(bodies.entropy_meta),
        entropy_spot=_payload(bodies.entropy_spot_meta), entropy_dexes=_payload(bodies.entropy_perp_dexs),
        lighter=_payload(bodies.lighter))
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    totals = [report["summary"][name]["total"] for name in _EXCHANGES]
    if report["errors"] and all(total == 0 for total in totals):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
