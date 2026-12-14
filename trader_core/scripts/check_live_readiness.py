"""Offline Phase 20 live-admission check. No credentials and no orders.

  uv run python scripts/check_live_readiness.py

Reads the newest Phase 13, 15, 18 and 19 JSON snapshots under ``reports/``.
A missing file is a blocker. Writes ``reports/phase20_live_readiness.json``
(gitignored with the rest of ``reports/``). Does not read ``~/.env.mainnet``
and does not change ``ENABLE_LIVE_TRADING``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.live_readiness import (  # noqa: E402
    ENABLE_LIVE_TRADING, evaluate, render_text, select_target,
)

DEFAULT_REPORTS = ROOT / "reports"
DEFAULT_OUT = DEFAULT_REPORTS / "phase20_live_readiness.json"
_PHASES = (13, 15, 18, 19)


def latest_snapshot(directory: Path, phase: int) -> Path | None:
    matches = [path for path in directory.glob(f"phase{phase}_*.json") if path.is_file()]
    if not matches:
        return None
    return max(matches, key=lambda path: (path.stat().st_mtime_ns, path.name))


def _load(path: Path | None) -> dict | None:
    if path is None:
        return None
    body = json.loads(path.read_text())
    if not isinstance(body, dict):
        raise ValueError(f"{path} is not a JSON object")
    return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reports", default=str(DEFAULT_REPORTS), help="directory of phase snapshots")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--pair", default="", help="hedge pair key; default is the newest ranker candidate")
    parser.add_argument("--underlying", default="", help="underlying symbol; default follows --pair selection")
    parser.add_argument("--notional-usd", default="", help="pilot notional; default is the phase 15 notional")
    parser.add_argument("--exposure-usd", default="", help="current pilot exposure; omitted means unverified")
    parser.add_argument("--daily-loss-usd", default="", help="current daily loss; omitted means unverified")
    args = parser.parse_args(argv)
    if ENABLE_LIVE_TRADING is not False:
        print("ENABLE_LIVE_TRADING must stay false", file=sys.stderr)
        return 1
    directory = Path(args.reports)
    paths = {phase: latest_snapshot(directory, phase) for phase in _PHASES}
    docs = {phase: _load(paths[phase]) for phase in _PHASES}
    chosen = select_target(docs[15], docs[13])
    pair = args.pair or (chosen[0] if chosen else "")
    underlying = args.underlying or (chosen[1] if chosen else "")
    report = evaluate(
        docs[13], docs[15], docs[18], docs[19],
        pair=pair, underlying=underlying,
        notional_usd=args.notional_usd or None,
        total_exposure_usd=args.exposure_usd or None,
        daily_loss_usd=args.daily_loss_usd or None)
    report["sources"] = {f"phase{phase}": None if paths[phase] is None else str(paths[phase]) for phase in _PHASES}
    if report.get("enable_live_trading") is not False or report.get("orders_sent") is not False:
        print("admission report lost its offline lock", file=sys.stderr)
        return 1
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    return 0 if report["decision"] == "GO" else 1


if __name__ == "__main__":
    raise SystemExit(main())
