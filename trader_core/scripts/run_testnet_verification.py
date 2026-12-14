"""Read-only testnet probe, with an explicit far post-only lifecycle behind ``--execute-testnet``.

TESTNET ONLY. Refuses ``--live``, ``.env.mainnet``, and any URL the testnet EnvironmentGuard
does not already allow. Default mode sends no orders.

  uv run python scripts/run_testnet_verification.py --venue all
  uv run python scripts/run_testnet_verification.py --venue entropy --execute-testnet

Writes ``reports/phase19_testnet_verification.json`` (gitignored).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from trader_core.clock import SystemClock  # noqa: E402
from trader_core.dec import ZERO  # noqa: E402
from trader_core.exec_arcus import fetch_markets  # noqa: E402
from trader_core.exec_base import VenueId  # noqa: E402
from trader_core.exec_hyperliquid import fetch_all_mids, fetch_perp_meta, fetch_user_role  # noqa: E402
from trader_core.oms import OrderStatus  # noqa: E402
from trader_core.exec_lighter import fetch_public_json  # noqa: E402
from trader_core.models import VenueId as ModelVenueId  # noqa: E402
from trader_core.testnet_verifier import (  # noqa: E402
    FAILED, MainnetBlocked, MainnetUrlGuard, hyperliquid_info_user, render_text, summarize_lighter_tx,
    verify_venues,
)

DEFAULT_OUT = ROOT / "reports" / "phase19_testnet_verification.json"
DEFAULT_ENV = ROOT / ".env"
Q_USD = Decimal("10")
SYMBOL = "BTC"


def _refuse_live(argv: list[str]) -> None:
    if "--live" in argv:
        raise MainnetBlocked("refusing --live")


def load_testnet_dotenv(path: Path, guard: MainnetUrlGuard) -> None:
    """Load a testnet dotenv file. The path is rejected before it is read."""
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


def public_probe(venue: str, url: str, guard: MainnetUrlGuard) -> str:
    inner = guard.environment_guard
    if venue == "arcus":
        body = fetch_markets(inner, url, "BTC-USD")
        if not isinstance(body, (dict, list)) or not body:
            raise RuntimeError("empty markets payload")
        return "public GET /v1/markets"
    if venue == "entropy":
        mids = fetch_all_mids(inner, url)
        if not mids:
            raise RuntimeError("empty allMids payload")
        return "public POST /info allMids"
    if venue == "lighter":
        target = url.rstrip("/") + "/api/v1/orderBookDetails"
        guard.check_endpoint(ModelVenueId.LIGHTER, target)
        body = fetch_public_json(target, guard=inner)
        if not isinstance(body, dict) or not body:
            raise RuntimeError("empty orderBookDetails payload")
        return "public GET /api/v1/orderBookDetails"
    raise KeyError(venue)


_SEEN = frozenset({
    OrderStatus.ACKED, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED, OrderStatus.CANCELED,
    OrderStatus.REJECTED, OrderStatus.EXPIRED,
})
_DONE = frozenset({OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED, OrderStatus.FILLED})
_POLL_TRIES = 20


class _FarClient:
    """One event loop, one far post-only order: place, poll, cancel, poll until flat."""

    def __init__(self, adapter: object, order: object) -> None:
        self._adapter = adapter
        self._order = order
        self._loop = asyncio.new_event_loop()
        self._closed = False
        self._queries = 0
        self._terminal = False
        self._placed = False

    def place(self) -> dict[str, object]:
        try:
            self._loop.run_until_complete(self._adapter.submit_order(self._order))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "rejected", "filled_qty": "0", "error": _safe_error(exc)}
        note = _exchange_note(getattr(self._adapter, "_phase19_exchange", None))
        if note:
            return {"ok": False, "status": "rejected", "filled_qty": "0", "error": note}
        self._placed = True
        request = self._order.request  # type: ignore[attr-defined]
        result: dict[str, object] = {"ok": True, "status": "submitted", "filled_qty": "0",
                                     "price": format(request.price, "f"), "qty": format(request.qty, "f")}
        result.update(self._place_ack_fields())
        return result

    def query(self) -> dict[str, object]:
        self._queries += 1
        statuses = _SEEN if self._queries == 1 else _DONE
        try:
            state = self._loop.run_until_complete(self._wait(statuses))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "error", "filled_qty": "0", "error": _safe_error(exc)}
        if state is None:
            return {"ok": True, "status": "not_found", "filled_qty": "0"}
        if state.status in _DONE:
            self._terminal = True
        return {"ok": True, "status": state.status.value, "filled_qty": format(state.filled_qty, "f")}

    async def _wait(self, statuses: frozenset[OrderStatus]) -> object:
        last = None
        for _ in range(_POLL_TRIES):
            found = await self._adapter.query_order(self._order.client_order_id)  # type: ignore[attr-defined]
            last = found.found
            if last is not None and last.status in statuses:
                return last
            await asyncio.sleep(1)
        return last

    def cancel(self) -> dict[str, object]:
        try:
            self._loop.run_until_complete(self._adapter.cancel_order(self._order))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "cancel_failed", "filled_qty": "0", "error": _safe_error(exc)}
        note = _exchange_note(getattr(self._adapter, "_phase19_exchange", None))
        if note:
            return {"ok": False, "status": "cancel_failed", "filled_qty": "0", "error": note}
        return {"ok": True, "status": "cancel_sent", "filled_qty": "0"}

    def _place_ack_fields(self) -> dict[str, object]:
        extra: dict[str, object] = {}
        coi = getattr(self._order, "client_order_index", None)
        if coi is not None:
            extra["client_order_index"] = str(coi)
        ack = getattr(self._adapter, "_phase19_place_ack", None)
        if isinstance(ack, dict):
            if ack.get("code") is not None:
                extra["code"] = ack.get("code")
            if ack.get("tx_hash"):
                extra["tx_hash"] = str(ack["tx_hash"])
            if ack.get("message"):
                extra["message"] = str(ack["message"])[:180]
        return extra

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._placed and not self._terminal:
                self._loop.run_until_complete(self._adapter.cancel_order(self._order))  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        try:
            closer = getattr(self._adapter, "aclose", None)
            if closer is not None:
                self._loop.run_until_complete(closer())
        finally:
            self._loop.close()


def _venue_id(venue: str) -> VenueId:
    return {"arcus": VenueId.ARCUS, "entropy": VenueId.HYPERLIQUID, "lighter": VenueId.LIGHTER}[venue]


def _safe_error(exc: BaseException) -> str:
    text = re.sub(r"0x[0-9a-fA-F]{8,}", "0x…", str(exc))
    text = re.sub(r"\b[0-9a-fA-F]{32,}\b", "…", text)
    return f"{type(exc).__name__}: {text[:180]}"


def _exchange_note(data: Any) -> str:
    """Venue reject text from an order ack. Empty when the ack has no error."""
    if not isinstance(data, dict):
        return ""
    status = str(data.get("status") or "")
    if status.lower() not in ("", "ok"):
        return status[:180]
    response = data.get("response")
    payload = response.get("data") if isinstance(response, dict) else None
    statuses = payload.get("statuses") if isinstance(payload, dict) else None
    if not isinstance(statuses, list):
        return ""
    for item in statuses:
        if isinstance(item, dict) and item.get("error"):
            return str(item["error"])[:180]
    return ""


def _watch_lighter_ack(adapter: object) -> None:
    """Remember the create-order ack. Does not change what the adapter sends or returns."""
    orig = adapter._send_tx  # type: ignore[attr-defined]

    async def watching(rec: Mapping[str, Any]) -> Any:
        data = await orig(rec)
        if isinstance(rec, Mapping) and rec.get("client_order_index") is not None:
            setattr(adapter, "_phase19_place_ack", data)
        return data

    adapter._send_tx = watching  # type: ignore[attr-defined]


def _watch_exchange(adapter: object) -> None:
    orig = adapter._post  # type: ignore[attr-defined]

    async def watching(path: str, body: Mapping[str, Any]) -> Any:
        data = await orig(path, body)
        response = data.get("response") if isinstance(data, dict) else None
        payload = response.get("data") if isinstance(response, dict) else None
        if isinstance(payload, dict) and "statuses" in payload:
            setattr(adapter, "_phase19_exchange", data)
        return data

    adapter._post = watching  # type: ignore[attr-defined]


def lighter_profile_for_account(guard: MainnetUrlGuard, environ: Mapping[str, str]) -> object:
    """Use the documented testnet host that actually holds this account index."""
    from trader_core.exec_base import LIGHTER_CLASSIC_TESTNET, LIGHTER_RH_TESTNET

    idx = str(environ.get("LIGHTER_TESTNET_ACCOUNT_INDEX") or "").strip()
    if not idx:
        return LIGHTER_RH_TESTNET
    inner = guard.environment_guard
    for profile in (LIGHTER_RH_TESTNET, LIGHTER_CLASSIC_TESTNET):
        url = profile.rest_url.rstrip("/") + f"/api/v1/account?by=index&value={idx}"
        guard.check_endpoint(ModelVenueId.LIGHTER, url)
        try:
            body = fetch_public_json(url, guard=inner)
        except Exception:  # noqa: BLE001
            continue
        accounts = body.get("accounts") if isinstance(body, dict) else None
        if isinstance(accounts, list) and accounts:
            return profile
    return LIGHTER_RH_TESTNET


def make_execute_client(venue: str, guard: MainnetUrlGuard, environ: Mapping[str, str], clock: SystemClock, *,
                        lighter_rest: str | None = None, lighter_ws: str | None = None) -> _FarClient:
    """Build one far post-only client from the existing testnet adapters. Not used in read-only mode."""
    import run_testnet_smoke as smoke
    from trader_core.dead_man_switch import lighter_dms_config
    from trader_core.exec_arcus import TESTNET_REST as ARCUS_REST, TESTNET_WS as ARCUS_WS, ArcusExecution, fetch_bbo
    from trader_core.exec_hyperliquid import (
        TESTNET_REST as HL_REST, TESTNET_WS as HL_WS, HyperliquidExecution,
    )
    from trader_core.exec_lighter import (
        TESTNET_CHAIN_ID, TESTNET_REST as LIGHTER_REST, TESTNET_WS as LIGHTER_WS, LighterExecution,
        LocalHttpLighterSigner,
    )
    from trader_core.lighter_rest import market_spec_for_symbol, mid_from_top, parse_order_book_details, parse_order_book_top
    from trader_core.order_align import FAR_BUY_FRACTION, align_qty, far_touch_price
    from trader_core.registry_sync import load_config, parse_arcus_specs, registry_from_config
    from trader_core.models import Side

    if guard.env != "testnet":
        raise MainnetBlocked("refusing execute outside testnet")
    inner = guard.environment_guard
    venue_id = _venue_id(venue)
    doc = load_config(ROOT / "config" / "instruments.json")
    lighter_rest = lighter_rest or LIGHTER_REST
    lighter_ws = lighter_ws or LIGHTER_WS
    if venue == "lighter":
        details_url = lighter_rest.rstrip("/") + "/api/v1/orderBookDetails"
        guard.check_endpoint(ModelVenueId.LIGHTER, details_url)
        details = fetch_public_json(details_url, guard=inner)
        doc = smoke.overlay_lighter_specs(doc, details, [SYMBOL])
    if venue == "arcus":
        markets = fetch_markets(inner, ARCUS_REST, "BTC-USD")
        doc = smoke.overlay_arcus_specs(doc, markets, [SYMBOL])
    registry = registry_from_config(doc, symbols=[SYMBOL])
    listing = registry.listing(venue_id, SYMBOL)
    if listing is None:
        raise RuntimeError(f"{SYMBOL} is not listed on {venue}")
    native = listing.native_symbol
    if venue == "arcus":
        adapter = ArcusExecution(
            inner, clock, registry, secret_hex=environ["ARCUS_TESTNET_SK"],
            api_key_hex=environ["ARCUS_TESTNET_API_KEY"], address=environ["ARCUS_TESTNET_ADDRESS"],
            account_index=int(environ.get("ARCUS_TESTNET_ACCOUNT_INDEX") or "0"),
            rest_url=ARCUS_REST, ws_url=ARCUS_WS, dry_run=False)
        mid, _top = fetch_bbo(inner, ARCUS_REST, native)
        min_base = ZERO
        specs = parse_arcus_specs(markets)
        live = specs.get(native) or specs.get(f"{SYMBOL}-USD")
        if live is not None:
            min_base = smoke.extra_min_base(live)
    elif venue == "entropy":
        listed, sz_decimals = fetch_perp_meta(inner, HL_REST)
        override = smoke.parse_asset_index(environ.get("HL_TESTNET_ASSET_INDEX") or "")
        asset = {**listed, **override}
        if native not in asset:
            raise RuntimeError(f"testnet meta has no asset index for {native}")
        adapter = HyperliquidExecution(
            inner, clock, secret_hex=environ["HL_TESTNET_AGENT_SK"],
            account_address=environ["HL_TESTNET_ACCOUNT_ADDRESS"], asset_index=asset,
            sz_decimals={native: sz_decimals.get(native, smoke.lot_decimals(listing.lot_size))},
            rest_url=HL_REST, ws_url=HL_WS, dry_run=False)
        role = fetch_user_role(inner, adapter.agent_address, HL_REST)
        adapter.account = hyperliquid_info_user(adapter.agent_address, adapter.account, role)
        _watch_exchange(adapter)
        mids = fetch_all_mids(inner, HL_REST)
        if native not in mids:
            raise RuntimeError(f"testnet allMids has no mid for {native}")
        mid = mids[native]
        min_base = ZERO
    else:
        trade_idx = int(environ.get("LIGHTER_TESTNET_API_KEY_INDEX") or "4")
        dms_raw = str(environ.get("LIGHTER_TESTNET_DMS_KEY_INDEX") or "").strip()
        dms_idx = int(dms_raw) if dms_raw else trade_idx
        cfg = lighter_dms_config(dms_key_slot=dms_idx, order_key_slot=trade_idx)
        signer_url = str(environ.get("LIGHTER_SIGNER_URL") or "").strip()
        guard.check_endpoint(ModelVenueId.LIGHTER, lighter_rest)
        adapter = LighterExecution(
            inner, clock, registry, signer=LocalHttpLighterSigner(signer_url),
            account_index=int(environ.get("LIGHTER_TESTNET_ACCOUNT_INDEX") or "0"),
            api_key_index=cfg.order_key_slot or 0, dms_key_index=cfg.dms_key_slot or 1,
            rest_url=lighter_rest, ws_url=lighter_ws, chain_id=TESTNET_CHAIN_ID, dry_run=False)
        _watch_lighter_ack(adapter)
        spec = market_spec_for_symbol(parse_order_book_details(details), SYMBOL)
        if listing.market_id in (0, 1):
            raise MainnetBlocked("refusing a Lighter market id that looks like a mainnet default")
        book_url = (lighter_rest.rstrip("/")
                    + f"/api/v1/orderBookOrders?market_id={spec.market_id}&limit=1")
        guard.check_endpoint(ModelVenueId.LIGHTER, book_url)
        top = parse_order_book_top(fetch_public_json(book_url, guard=inner))
        mid = mid_from_top(*top)
        if mid is None:
            mid = spec.mark_price
        if mid is None:
            raise RuntimeError("no Lighter testnet mid")
        min_base = smoke.extra_min_base(spec)
    book = smoke.book_spec(listing, min_base=min_base)
    far = far_touch_price(mid, book["tick"], Side.BUY, fraction=FAR_BUY_FRACTION)
    qty = align_qty(Q_USD / mid, book["lot"], far, min_base=book["min_base"], min_quote=book["min_quote"])
    order = smoke.build_dummy_order(venue_id, SYMBOL, native, qty, far, clock.now_ms(),
                                    intent_id=f"phase19-{venue}-{clock.now_ms()}")
    return _FarClient(adapter, order)


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        _refuse_live(raw)
    except MainnetBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--venue", default="all", choices=("arcus", "entropy", "lighter", "all"))
    parser.add_argument("--execute-testnet", action="store_true",
                        help="place, query, and cancel one far post-only order per ready venue")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--env-file", default=str(DEFAULT_ENV))
    args = parser.parse_args(raw)
    guard = MainnetUrlGuard()
    try:
        load_testnet_dotenv(Path(args.env_file), guard)
        guard.assert_process_env(os.environ)
    except MainnetBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 1
    venues = ("arcus", "entropy", "lighter") if args.venue == "all" else (args.venue,)
    clock = SystemClock()
    endpoints: dict[str, str] = {}
    lighter_rest = lighter_ws = None
    if args.execute_testnet and "lighter" in venues:
        profile = lighter_profile_for_account(guard, os.environ)
        lighter_rest, lighter_ws = profile.rest_url, profile.ws_url
        endpoints["lighter"] = lighter_rest

    def client_for(venue: str) -> _FarClient:
        return make_execute_client(venue, guard, os.environ, clock,
                                   lighter_rest=lighter_rest, lighter_ws=lighter_ws)

    def lookup_lighter_tx(tx_hash: str) -> dict[str, object]:
        if not lighter_rest:
            raise RuntimeError("no lighter testnet host")
        url = lighter_rest.rstrip("/") + "/api/v1/tx?by=hash&value=" + tx_hash
        guard.check_endpoint(ModelVenueId.LIGHTER, url)
        body = fetch_public_json(url, guard=guard.environment_guard)
        return summarize_lighter_tx(body if isinstance(body, dict) else None)

    try:
        report = verify_venues(
            venues, execute=args.execute_testnet, environ=os.environ, clock=clock, public_probe=public_probe,
            lifecycle_client=client_for if args.execute_testnet else None,
            endpoints=endpoints or None,
            tx_lookup=lookup_lighter_tx if args.execute_testnet and lighter_rest else None)
    except MainnetBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 1
    text = render_text(report)
    print(text, end="" if text.endswith("\n") else "\n")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"wrote {out}")
    failed = [row["venue"] for row in report["venues"] if row["status"] == FAILED]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
