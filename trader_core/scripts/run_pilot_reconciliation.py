"""Read-only Arcus and Entropy exposure / daily-loss reconciliation.

Refuses ``--live`` and a mainnet env file. Sends no orders and does not change
``ENABLE_LIVE_TRADING``. A failed read or a missing field is ``UNVERIFIED`` and
is never stored as zero.

The default Entropy read is the testnet info host. ``--entropy-info-env mainnet_public``
with ``--entropy-public-address`` switches only that venue to the unsigned public
mainnet ``/info`` host (``allMids``, ``clearinghouseState`` for dex ``io``, and
``portfolio``). It does not load a mainnet env file or a private key.

  uv run python scripts/run_pilot_reconciliation.py
  uv run python scripts/run_pilot_reconciliation.py --entropy-info-env mainnet_public \\
      --entropy-public-address 0x...

Writes ``reports/phase20_pilot_reconciliation.json`` (gitignored with ``trader_core/reports/``).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.clock import SystemClock  # noqa: E402
from trader_core.exec_arcus import TESTNET_REST as ARCUS_REST  # noqa: E402
from trader_core.exec_arcus import fetch_markets, fetch_public_json  # noqa: E402
from trader_core.exec_base import VenueId  # noqa: E402
from trader_core.exec_hyperliquid import (  # noqa: E402
    TESTNET_REST as HL_REST, fetch_all_mids, fetch_info_read, fetch_public_mainnet_info, fetch_user_role,
)
from trader_core.pilot_reconciliation import (  # noqa: E402
    DAY_MS, ENABLE_LIVE_TRADING, FILL_PAGE_LIMIT, INFO_SOURCE_MAINNET_PUBLIC, build_snapshot,
    parse_arcus_venue, parse_entropy_venue, render_text,
)
from trader_core.testnet_verifier import MainnetBlocked, MainnetUrlGuard, hyperliquid_info_user  # noqa: E402

DEFAULT_OUT = ROOT / "reports" / "phase20_pilot_reconciliation.json"
DEFAULT_ENV = ROOT / ".env"


def _refuse_live(argv: list[str]) -> None:
    if "--live" in argv:
        raise MainnetBlocked("refusing --live")


def load_testnet_dotenv(path: Path, guard: MainnetUrlGuard) -> None:
    """Load the project testnet dotenv. The path is rejected before it is read."""
    guard.assert_env_file(path)
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def _error_name(exc: BaseException) -> str:
    return type(exc).__name__


def _arcus_index() -> str:
    raw = os.environ.get("ARCUS_TESTNET_ACCOUNT_INDEX", "0").strip()
    if len(raw) == 1 and raw.isdigit():
        return raw
    return ""


def _address(value: str) -> str:
    text = value.strip().lower()
    if len(text) == 42 and text.startswith("0x") and all(ch in "0123456789abcdef" for ch in text[2:]):
        return text
    return ""


def _query(pairs: tuple[tuple[str, str], ...]) -> str:
    return "&".join(key + "=" + value for key, value in pairs)


def collect_arcus(guard: MainnetUrlGuard, now_ms: int) -> dict[str, Any]:
    inner = guard.environment_guard
    markets_ok = False
    try:
        body = fetch_markets(inner, ARCUS_REST, "BTC-USD")
        markets_ok = isinstance(body, (dict, list)) and bool(body)
    except Exception:
        markets_ok = False
    address = _address(os.environ.get("ARCUS_TESTNET_ADDRESS", ""))
    index = _arcus_index()
    if not address or not index:
        return parse_arcus_venue(None, None, now_ms=now_ms, markets_ok=markets_ok, error="account_unresolved")
    day_start_us = (now_ms // DAY_MS) * DAY_MS * 1000
    try:
        positions_url = ARCUS_REST + "/v1/positions?" + _query((("address", address), ("accountIndex", index)))
        fills_url = ARCUS_REST + "/v1/fills?" + _query((
            ("address", address), ("accountIndex", index),
            ("from", str(day_start_us)), ("limit", str(FILL_PAGE_LIMIT)),
        ))
        guard.check_endpoint(VenueId.ARCUS, positions_url)
        positions = fetch_public_json(positions_url, guard=inner)
        fills = fetch_public_json(fills_url, guard=inner)
    except Exception as exc:
        return parse_arcus_venue(None, None, now_ms=now_ms, markets_ok=markets_ok, error=_error_name(exc))
    return parse_arcus_venue(positions, fills, now_ms=now_ms, markets_ok=markets_ok)


def _info_user(guard: MainnetUrlGuard) -> str:
    configured = os.environ.get("HL_TESTNET_ACCOUNT_ADDRESS", "").strip()
    if not configured:
        return ""
    role = fetch_user_role(guard.environment_guard, configured, HL_REST)
    return hyperliquid_info_user(configured, configured, role)


def collect_entropy_public(address: str, now_ms: int) -> dict[str, Any]:
    """Unsigned public mainnet ``io`` book. A failed query stays unverified."""
    public = _address(address)
    if not public:
        return parse_entropy_venue(
            None, None, None, now_ms=now_ms, mids_ok=False, hip3_error="account_unresolved",
            info_source=INFO_SOURCE_MAINNET_PUBLIC)
    mids_ok = False
    try:
        mids_ok = bool(fetch_public_mainnet_info("allMids"))
    except Exception:
        mids_ok = False

    def _read(info_type: str, dex: str | None = None) -> tuple[Any, str | None]:
        try:
            return fetch_public_mainnet_info(info_type, user=public, dex=dex), None
        except Exception as exc:
            return None, _error_name(exc)

    hip3, hip3_error = _read("clearinghouseState", "io")
    portfolio, portfolio_error = _read("portfolio")
    return parse_entropy_venue(
        None, hip3, portfolio, now_ms=now_ms, mids_ok=mids_ok,
        hip3_error=hip3_error, portfolio_error=portfolio_error,
        info_source=INFO_SOURCE_MAINNET_PUBLIC)


def collect_entropy(guard: MainnetUrlGuard, now_ms: int) -> dict[str, Any]:
    inner = guard.environment_guard
    mids_ok = False
    try:
        mids_ok = bool(fetch_all_mids(inner, HL_REST))
    except Exception:
        mids_ok = False
    try:
        user = _info_user(guard)
    except Exception as exc:
        return parse_entropy_venue(
            None, None, None, now_ms=now_ms, mids_ok=mids_ok, core_error=_error_name(exc))
    if not user:
        return parse_entropy_venue(None, None, None, now_ms=now_ms, mids_ok=mids_ok, core_error="account_unresolved")

    def _read(info_type: str, dex: str | None = None) -> tuple[Any, str | None]:
        try:
            return fetch_info_read(inner, info_type, user, HL_REST, dex=dex), None
        except Exception as exc:
            return None, _error_name(exc)

    core, core_error = _read("clearinghouseState")
    hip3, hip3_error = _read("clearinghouseState", "io")
    portfolio, portfolio_error = _read("portfolio")
    return parse_entropy_venue(
        core, hip3, portfolio, now_ms=now_ms, mids_ok=mids_ok,
        core_error=core_error, hip3_error=hip3_error, portfolio_error=portfolio_error)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        _refuse_live(argv)
    except MainnetBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--entropy-info-env", default="testnet", choices=("testnet", "mainnet_public"))
    parser.add_argument("--entropy-public-address", default="")
    args = parser.parse_args(argv)
    if ENABLE_LIVE_TRADING is not False:
        print("ENABLE_LIVE_TRADING must stay false", file=sys.stderr)
        return 1
    public_entropy = args.entropy_info_env == "mainnet_public"
    if public_entropy and not _address(args.entropy_public_address):
        print("entropy public address is required", file=sys.stderr)
        return 1
    if not public_entropy and args.entropy_public_address:
        print("entropy public address requires mainnet_public", file=sys.stderr)
        return 1
    guard = MainnetUrlGuard()
    try:
        load_testnet_dotenv(DEFAULT_ENV, guard)
        guard.assert_process_env(os.environ)
    except MainnetBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 1
    now_ms = SystemClock().now_ms()
    if public_entropy:
        entropy = collect_entropy_public(args.entropy_public_address, now_ms)
    else:
        entropy = collect_entropy(guard, now_ms)
    snapshot = build_snapshot(collect_arcus(guard, now_ms), entropy, now_ms=now_ms)
    if snapshot.get("enable_live_trading") is not False or snapshot.get("orders_sent") is not False:
        print("reconciliation lost its offline lock", file=sys.stderr)
        return 1
    if snapshot.get("is_simulated") is not False or snapshot.get("mainnet") is not False:
        print("reconciliation lost its read-only mark", file=sys.stderr)
        return 1
    text = render_text(snapshot)
    print(text, end="" if text.endswith("\n") else "\n")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(snapshot, indent=2) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
