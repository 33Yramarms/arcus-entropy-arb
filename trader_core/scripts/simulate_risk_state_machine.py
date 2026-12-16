"""Offline fault injection for the risk state machine. No credentials and no orders.

  uv run python scripts/simulate_risk_state_machine.py

Runs five fixed scenarios and writes ``reports/phase18_risk_simulation.json``
(gitignored). The report is ``mode=RISK_SIM``, ``is_simulated=true``, and
``enable_live_trading=false``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.risk_state_machine import render_text, run_simulation  # noqa: E402

DEFAULT_OUT = ROOT / "reports" / "phase18_risk_simulation.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args(argv)
    report = run_simulation()
    if report.get("is_simulated") is not True or report.get("mode") != "RISK_SIM":
        print("risk report is missing its simulated marker", file=sys.stderr)
        return 1
    if report.get("enable_live_trading") is not False:
        print("ENABLE_LIVE_TRADING must stay false", file=sys.stderr)
        return 1
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
