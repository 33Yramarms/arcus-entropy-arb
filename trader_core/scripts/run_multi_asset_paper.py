"""Offline multi-asset paper session. No credentials and no exchange orders.

  uv run python scripts/run_multi_asset_paper.py
  uv run python scripts/run_multi_asset_paper.py --phase15

The default run is a fixed scenario suite. ``--phase15`` walks
``reports/phase15_opportunities.json`` and does not reserve non-actionable rows.
Writes ``reports/phase17_paper_trading.json`` (gitignored). Every report is
``mode=PAPER`` and ``is_simulated=true``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.dec import D  # noqa: E402
from trader_core.multi_asset_paper import render_text, run_builtin_suite, run_phase15_dry  # noqa: E402

DEFAULT_SCAN = ROOT / "reports" / "phase15_opportunities.json"
DEFAULT_OUT = ROOT / "reports" / "phase17_paper_trading.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phase15", action="store_true", help="dry-run the Phase 15 opportunity snapshot")
    parser.add_argument("--scan", default=str(DEFAULT_SCAN))
    parser.add_argument("--notional-usd", default="50")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args(argv)
    if args.phase15:
        scan_path = Path(args.scan)
        if not scan_path.is_file():
            print(f"missing phase 15 snapshot: {scan_path}", file=sys.stderr)
            return 1
        try:
            notional = D(args.notional_usd)
        except (TypeError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        report = run_phase15_dry(json.loads(scan_path.read_text()), notional)
        out = Path(args.out).with_name("phase17_paper_phase15_dry.json")
    else:
        report = run_builtin_suite()
        out = Path(args.out)
    if report.get("is_simulated") is not True or report.get("mode") != "PAPER":
        print("paper report is missing its simulated marker", file=sys.stderr)
        return 1
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    if not report["reconciliation"]["all_reserved_zero"]:
        print("margin was not fully released", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
