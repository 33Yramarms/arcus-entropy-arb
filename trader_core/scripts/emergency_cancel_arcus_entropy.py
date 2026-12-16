#!/usr/bin/env python3
"""Cancel working Arcus orders and Entropy io orders, then print residual quantities.

``--dry-run`` is the default and sends nothing. ``--execute`` reads the six mainnet
credential names from the process environment and sends the cancels. It does not open
a new order. A remaining quantity is printed for a manual close.
"""
from __future__ import annotations

import argparse
import sys
from typing import Any, Callable, Mapping

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.clock import SystemClock  # noqa: E402
from trader_core.exec_base import install_redaction  # noqa: E402
from trader_core.exec_entropy_pilot import execute_emergency  # noqa: E402
from trader_core.live_readiness import ENABLE_LIVE_TRADING  # noqa: E402
from trader_core.pilot_arcus_entropy import (  # noqa: E402
    PilotRefused, credential_states, missing_credentials, render_emergency,
)

Cancel = Callable[[], tuple[int, str]]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="print the cancel plan and do not send (default)")
    parser.add_argument("--execute", action="store_true", help="send the bilateral cancel")
    return parser.parse_args(argv)


def main(
        argv: list[str] | None = None,
        *,
        environ: Mapping[str, str] | None = None,
        cancel: Cancel | None = None,
) -> int:
    install_redaction()
    if ENABLE_LIVE_TRADING is not False:
        print("ENABLE_LIVE_TRADING must stay false", file=sys.stderr)
        return 1
    args = parse_args(argv)
    if args.execute and args.dry_run:
        print("refused: dry-run and execute together", file=sys.stderr)
        return 1
    execute = bool(args.execute)
    env = environ if environ is not None else __import__("os").environ
    print(render_emergency(execute=execute))
    print("credentials:")
    for name, state in credential_states(env):
        print(f"  {name} {state}")
    if not execute:
        return 0
    missing = missing_credentials(env)
    if missing:
        print("refused: missing " + ",".join(missing), file=sys.stderr)
        return 1
    try:
        if cancel is None:
            code, text = execute_emergency(env, SystemClock())
        else:
            code, text = cancel()
    except PilotRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print("cancel failed", file=sys.stderr)
        return 2
    print(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
