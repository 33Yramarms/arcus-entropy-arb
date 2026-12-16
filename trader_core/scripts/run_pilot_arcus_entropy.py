#!/usr/bin/env python3
"""Arcus x Entropy small-capital pilot.

Default is DRY_RUN: read the public books, run the Phase 20 admission check, and print
the order plan. No order is sent.

A real order requires every one of ``--live``, ``--i-understand-mainnet-live``, and
process environment ``ENABLE_LIVE_TRADING=true``, plus a fresh Phase 20 admission whose
only allowed blocker is the manual switch. Hard caps: notional <= 50 (default 25),
``--max-cycles`` 1, symbol MU.

Credentials are read from the process environment only. SIGINT or SIGTERM stops new
opens and cancels working orders on both books.
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.clock import SystemClock  # noqa: E402
from trader_core.exec_base import install_redaction  # noqa: E402
from trader_core.exec_entropy_pilot import cancel_both, fetch_pilot_books, place_both  # noqa: E402
from trader_core.live_readiness import (  # noqa: E402
    ENABLE_LIVE_TRADING, evaluate, render_text,
)
from trader_core.pilot_arcus_entropy import (  # noqa: E402
    MAX_CYCLES_DEFAULT, PAIR, Q_USD_DEFAULT, PilotRefused, actionable_direction, admission_blockers,
    build_plan, credential_states, parse_limits, pilot_mode, render_plan, stop_text,
)

DEFAULT_REPORTS = ROOT / "reports"
_PHASES = (13, 15, 18, 19)
RECONCILIATION_NAME = "phase20_pilot_reconciliation.json"
Place = Callable[[], None]
Cancel = Callable[[], tuple[int, str]]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbol", default="MU")
    parser.add_argument("--q-usd", default=str(Q_USD_DEFAULT))
    parser.add_argument("--max-cycles", type=int, default=MAX_CYCLES_DEFAULT)
    parser.add_argument("--dry-run", action="store_true", help="print the plan and do not send (this is the default)")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--i-understand-mainnet-live", action="store_true")
    parser.add_argument("--reports", default=str(DEFAULT_REPORTS))
    return parser.parse_args(argv)


def _latest(directory: Path, phase: int) -> Path | None:
    matches = [path for path in directory.glob(f"phase{phase}_*.json") if path.is_file()]
    if not matches:
        return None
    return max(matches, key=lambda path: (path.stat().st_mtime_ns, path.name))


def _read_json(path: Path | None) -> dict | None:
    if path is None:
        return None
    body = json.loads(path.read_text())
    if not isinstance(body, dict):
        raise PilotRefused(f"{path.name} is not a JSON object")
    return body


def load_admission(directory: Path, symbol: str, q_usd: object, clock: SystemClock) -> tuple[dict[str, Any], dict | None]:
    paths = {phase: _latest(directory, phase) for phase in _PHASES}
    docs = {phase: _read_json(paths[phase]) for phase in _PHASES}
    recon_path = directory / RECONCILIATION_NAME
    reconciliation = _read_json(recon_path) if recon_path.is_file() else None
    report = evaluate(
        docs[13], docs[15], docs[18], docs[19],
        pair=PAIR, underlying=symbol, notional_usd=q_usd,
        reconciliation=reconciliation, now_ms=clock.now_ms())
    phase15 = docs[15]
    return report, phase15


def live_cycle(stop: threading.Event, place: Place, cancel: Cancel) -> int:
    """One cycle. A stop that is already set never calls ``place``."""
    if stop.is_set():
        print(stop_text(placed=False))
        return 0
    try:
        place()
    except PilotRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        print(stop_text(placed=False))
        return 2
    except Exception:
        print("open failed", file=sys.stderr)
        print(stop_text(placed=False))
        return 2
    print("orders_sent=true")
    print("cycle=1 waiting for SIGINT or SIGTERM")
    stop.wait()
    print(stop_text(placed=True))
    try:
        code, text = cancel()
    except Exception:
        print("cancel failed", file=sys.stderr)
        return 2
    print(text)
    return code


def main(
        argv: list[str] | None = None,
        *,
        environ: Mapping[str, str] | None = None,
        books: Any = None,
        report: Mapping[str, Any] | None = None,
        phase15: Mapping[str, Any] | None = None,
        place: Place | None = None,
        cancel: Cancel | None = None,
        stop: threading.Event | None = None,
        install_signals: bool = True,
        clock: SystemClock | None = None,
) -> int:
    install_redaction()
    if ENABLE_LIVE_TRADING is not False:
        print("ENABLE_LIVE_TRADING must stay false", file=sys.stderr)
        return 1
    args = parse_args(argv)
    env = environ if environ is not None else __import__("os").environ
    try:
        symbol, q_usd, cycles = parse_limits(args.symbol, args.q_usd, args.max_cycles)
        mode = pilot_mode(
            live=bool(args.live), understand=bool(args.i_understand_mainnet_live),
            dry_run=bool(args.dry_run), enable_env=env.get("ENABLE_LIVE_TRADING"))
    except PilotRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(
        f"phase21 arcus x entropy pilot  mode={mode}  orders_sent=false  "
        f"symbol={symbol}  q_usd={q_usd}  max_cycles={cycles}")
    print(
        "locks: live={live} understand={understand} enable_live_trading_env={enabled}".format(
            live=str(bool(args.live)).lower(),
            understand=str(bool(args.i_understand_mainnet_live)).lower(),
            enabled=str(env.get("ENABLE_LIVE_TRADING") == "true").lower()))
    print("credentials:")
    for name, state in credential_states(env):
        print(f"  {name} {state}")
    tick = clock or SystemClock()
    try:
        if report is None:
            report, loaded_phase15 = load_admission(Path(args.reports), symbol, q_usd, tick)
            if phase15 is None:
                phase15 = loaded_phase15
        text = render_text(report)
    except PilotRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print("refused: admission snapshot could not be read", file=sys.stderr)
        return 1
    print(text, end="" if text.endswith("\n") else "\n")
    blockers = admission_blockers(report)
    print("live_admission=" + ("CLEAR" if not blockers else "BLOCKED " + ",".join(blockers)))
    if mode == "LIVE" and blockers:
        print("refused: phase 20 admission is not clear", file=sys.stderr)
        return 1
    try:
        if books is None:
            fetched = fetch_pilot_books(symbol)
        elif callable(books):
            fetched = books()
        else:
            fetched = books
        plan = build_plan(
            symbol=symbol, q_usd=q_usd, direction=actionable_direction(phase15, symbol),
            arcus_bid=fetched["arcus_bid"], arcus_ask=fetched["arcus_ask"], arcus_spec=fetched["spec"],
            entropy_bid=fetched["entropy_bid"], entropy_ask=fetched["entropy_ask"],
            sz_decimals=fetched["entropy"]["sz_decimals"], coin=fetched["entropy"]["coin"],
            asset=fetched["entropy"]["asset"])
    except PilotRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print("refused: public book request failed", file=sys.stderr)
        return 1
    print(render_plan(plan))
    if mode != "LIVE":
        print("done: no order was sent; residual exposure from this process: none")
        return 0
    if plan.get("sendable") is not True:
        print("refused: plan is not sendable", file=sys.stderr)
        return 1
    if stop is None:
        stop = threading.Event()
        if install_signals:
            def _handle(signum: int, _frame: Any) -> None:
                stop.set()
            signal.signal(signal.SIGINT, _handle)
            signal.signal(signal.SIGTERM, _handle)
    if place is None:
        def place() -> None:
            place_both(plan, env, tick)
    if cancel is None:
        def cancel() -> tuple[int, str]:
            return cancel_both(env, tick)
    return live_cycle(stop, place, cancel)


if __name__ == "__main__":
    raise SystemExit(main())
