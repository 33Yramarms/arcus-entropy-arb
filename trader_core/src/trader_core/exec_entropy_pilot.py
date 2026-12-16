"""Network path for the Arcus x Entropy pilot. Credentials come from the caller.

Public book reads use the mainnet market-data check. A signed Entropy request goes through
``post_entropy_mainnet``, which refuses a testnet guard. This module does not read an env file.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping

from trader_core.clock import Clock
from trader_core.dec import D, loads as dec_loads
from trader_core.exec_arcus import ArcusExecution, fetch_bbo, fetch_markets
from trader_core.exec_base import (
    ARCUS_MAINNET, ENTROPY_PUBLIC_INFO, MAINNET_ENV, BusinessRejectError, EnvironmentGuard,
)
from trader_core.exec_hyperliquid import post_entropy_mainnet
from trader_core.models import AssetClass, CanonicalInstrument, Side, VenueId, VenueInstrument
from trader_core.oms import (
    LegRole, OrderRequest, OrderSnapshot, OrderStatus, OrderType, TimeInForce, make_client_order_id,
)
from trader_core.pilot_arcus_entropy import (
    RESTING_MS, PilotRefused, entropy_asset_map, entropy_cancel_targets, missing_credentials,
    order_status_counts, parse_arcus_market, resolve_entropy_asset, shutdown_report,
)
from trader_core.registry import InstrumentRegistry
from trader_core.universe_scanner import parse_entropy_l2

_INFO_TYPES = frozenset({"l2Book", "metaAndAssetCtxs", "perpDexs", "openOrders", "clearinghouseState"})
_LAST_NONCE = [0]
_CANCEL_BATCH = 20


def _address(value: str, label: str) -> str:
    text = value.strip().lower()
    if len(text) != 42 or not text.startswith("0x") or any(ch not in "0123456789abcdef" for ch in text[2:]):
        raise PilotRefused(f"{label} is not a public address")
    return text


def _account_index(value: str) -> int:
    if not isinstance(value, str) or not value.isdigit():
        raise PilotRefused("ARCUS_MAINNET_ACCOUNT_INDEX is not an integer")
    return int(value)


def read_credentials(environ: Mapping[str, str]) -> dict[str, Any]:
    """Copy the six required process values. The returned object must not be printed."""
    missing = missing_credentials(environ)
    if missing:
        raise PilotRefused("missing " + ",".join(missing))
    return {
        "arcus_sk": environ["ARCUS_MAINNET_SK"].strip(),
        "arcus_api_key": environ["ARCUS_MAINNET_API_KEY"].strip(),
        "arcus_address": _address(environ["ARCUS_MAINNET_ADDRESS"], "ARCUS_MAINNET_ADDRESS"),
        "account_index": _account_index(environ["ARCUS_MAINNET_ACCOUNT_INDEX"]),
        "hl_sk": environ["HL_MAINNET_AGENT_SK"].strip(),
        "hl_address": _address(environ["HL_MAINNET_ACCOUNT_ADDRESS"], "HL_MAINNET_ACCOUNT_ADDRESS"),
    }


def _nonce(clock: Clock) -> int:
    now = clock.now_ms()
    if not isinstance(now, int) or isinstance(now, bool) or now < 0:
        raise PilotRefused("clock is not a millisecond timestamp")
    if now <= _LAST_NONCE[0]:
        now = _LAST_NONCE[0] + 1
    _LAST_NONCE[0] = now
    return now


def post_entropy_info(payload: Mapping[str, Any], *, timeout_s: int = 10, opener: Any = None) -> Any:
    """Unsigned POST to the public Entropy info URL. Not the exchange URL."""
    info_type = payload.get("type")
    if info_type not in _INFO_TYPES:
        raise BusinessRejectError(VenueId.HYPERLIQUID, "info type is not a pilot read")
    if "user" in payload and info_type in ("l2Book", "metaAndAssetCtxs", "perpDexs"):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "this info read does not take an account")
    if payload.get("dex") not in (None, "io"):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "dex is not the io book")
    guard = EnvironmentGuard(MAINNET_ENV)
    guard.check_market_data_endpoint(ENTROPY_PUBLIC_INFO)
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    send = urlopen if opener is None else opener
    req = Request(
        ENTROPY_PUBLIC_INFO, data=json.dumps(dict(payload)).encode("utf-8"), method="POST",
        headers={"User-Agent": "trader-core-entropy-pilot", "Content-Type": "application/json"})
    try:
        with send(req, timeout=timeout_s) as resp:  # noqa: S310 — market-data host already checked
            raw = resp.read()
    except HTTPError as exc:
        raise BusinessRejectError(VenueId.HYPERLIQUID, f"info http {exc.code}") from None
    return dec_loads(raw) if raw else None


def fetch_pilot_books(symbol: str, *, timeout_s: int = 10) -> dict[str, Any]:
    """Public Arcus top of book plus the Entropy io book for ``symbol``. No credentials."""
    guard = EnvironmentGuard(MAINNET_ENV)
    native = symbol + "-USD"
    try:
        markets = fetch_markets(guard, ARCUS_MAINNET.rest_url, native, timeout_s=timeout_s)
        spec = parse_arcus_market(markets, native)
        _mid, (bid, ask) = fetch_bbo(guard, ARCUS_MAINNET.rest_url, native, timeout_s=timeout_s)
        meta = post_entropy_info({"type": "metaAndAssetCtxs", "dex": "io"}, timeout_s=timeout_s)
        dexs = post_entropy_info({"type": "perpDexs"}, timeout_s=timeout_s)
        asset = resolve_entropy_asset(dexs, meta, symbol)
        book = post_entropy_info(
            {"type": "l2Book", "coin": asset["coin"], "dex": "io"}, timeout_s=timeout_s)
        entropy_bid, entropy_ask, _ts, _err = parse_entropy_l2(book)
    except PilotRefused:
        raise
    except Exception as exc:
        raise PilotRefused(f"public book request failed ({type(exc).__name__})") from None
    if entropy_bid is None or entropy_ask is None:
        raise PilotRefused("entropy book missing")
    return {
        "arcus_bid": bid,
        "arcus_ask": ask,
        "spec": spec,
        "entropy_bid": entropy_bid,
        "entropy_ask": entropy_ask,
        "entropy": asset,
    }


def _registry(plan: Mapping[str, Any]) -> InstrumentRegistry:
    market_id = plan.get("arcus_market_id")
    if isinstance(market_id, bool) or not isinstance(market_id, int):
        raise PilotRefused("arcus marketId is missing")
    tick = D(str(plan.get("arcus_tick") or ""))
    lot = D(str(plan.get("arcus_lot") or ""))
    native = str(plan.get("arcus_native") or "")
    if not native or tick <= 0 or lot <= 0:
        raise PilotRefused("arcus order grid is missing")
    registry = InstrumentRegistry()
    registry.register(CanonicalInstrument(
        str(plan["symbol"]), AssetClass.US_EQUITY_ETF, (
            VenueInstrument(
                VenueId.ARCUS, native, "USD", D(1), tick, lot, D(0),
                market_id=market_id, fee_class="equity"),
        )))
    return registry


def _arcus(creds: Mapping[str, Any], clock: Clock, plan: Mapping[str, Any] | None) -> ArcusExecution:
    registry = _registry(plan) if plan is not None else InstrumentRegistry()
    try:
        return ArcusExecution(
            EnvironmentGuard(MAINNET_ENV), clock, registry,
            secret_hex=str(creds["arcus_sk"]), api_key_hex=str(creds["arcus_api_key"]),
            address=str(creds["arcus_address"]), account_index=int(creds["account_index"]),
            rest_url=ARCUS_MAINNET.rest_url, ws_url=ARCUS_MAINNET.ws_url, dry_run=False)
    except ValueError:
        raise PilotRefused("arcus credentials rejected") from None


def _snapshot(plan: Mapping[str, Any], clock: Clock, *, venue: VenueId, leg: int) -> OrderSnapshot:
    side = Side.BUY if (plan["arcus_side"] if venue is VenueId.ARCUS else plan["entropy_side"]) == "BUY" else Side.SELL
    native = str(plan["arcus_native"] if venue is VenueId.ARCUS else plan["entropy_coin"])
    price = D(str(plan["arcus_price"] if venue is VenueId.ARCUS else plan["entropy_price"]))
    qty = D(str(plan["arcus_qty"] if venue is VenueId.ARCUS else plan["entropy_qty"]))
    now = clock.now_ms()
    request = OrderRequest(
        "pilot", "pilot", LegRole.PRIMARY, leg, 0, venue, str(plan["symbol"]), native, side, qty, price,
        OrderType.LIMIT, TimeInForce.POST_ONLY, "pilot", expiry_ms=now + RESTING_MS)
    return OrderSnapshot(
        make_client_order_id(request), request, OrderStatus.RESERVED, D(0), D(0), D(0), now, now)


def _entropy_order(plan: Mapping[str, Any], cloid: str) -> dict[str, Any]:
    asset = plan.get("entropy_asset")
    if isinstance(asset, bool) or not isinstance(asset, int):
        raise PilotRefused("entropy asset id is missing")
    return {
        "type": "order",
        "orders": [{
            "a": asset,
            "b": plan.get("entropy_side") == "BUY",
            "p": str(plan.get("entropy_price") or ""),
            "s": str(plan.get("entropy_qty") or ""),
            "r": False,
            "t": {"limit": {"tif": "Alo"}},
            "c": cloid,
        }],
        "grouping": "na",
    }


def _entropy_cancel(creds: Mapping[str, Any], clock: Clock) -> dict[str, Any]:
    dexs = post_entropy_info({"type": "perpDexs"})
    meta = post_entropy_info({"type": "metaAndAssetCtxs", "dex": "io"})
    mapping = entropy_asset_map(dexs, meta)
    body = post_entropy_info({"type": "openOrders", "user": str(creds["hl_address"]), "dex": "io"})
    targets, skipped = entropy_cancel_targets(body, mapping)
    guard = EnvironmentGuard(MAINNET_ENV)
    cancelled = 0
    failed = skipped
    for start in range(0, len(targets), _CANCEL_BATCH):
        chunk = targets[start:start + _CANCEL_BATCH]
        try:
            post_entropy_mainnet(
                guard, str(creds["hl_sk"]), {"type": "cancel", "cancels": chunk}, _nonce(clock))
            cancelled += len(chunk)
        except (BusinessRejectError, PilotRefused):
            failed += len(chunk)
    return {"cancelled": cancelled, "failed": failed}


async def _arcus_cancel(creds: Mapping[str, Any], clock: Clock) -> dict[str, Any]:
    ex = _arcus(creds, clock, None)
    try:
        return await ex.cancel_open_orders()
    finally:
        await ex.aclose()


async def _arcus_positions(creds: Mapping[str, Any], clock: Clock) -> Any:
    ex = _arcus(creds, clock, None)
    try:
        return await ex.fetch_positions_body()
    finally:
        await ex.aclose()


def _entropy_positions(address: str) -> Any:
    return post_entropy_info({"type": "clearinghouseState", "user": address, "dex": "io"})


def place_both(plan: Mapping[str, Any], environ: Mapping[str, str], clock: Clock) -> dict[str, int]:
    """Submit the planned post-only pair. A partial failure cancels both books before raising."""
    if plan.get("sendable") is not True:
        raise PilotRefused("plan is not sendable")
    creds = read_credentials(environ)
    arcus_order = _snapshot(plan, clock, venue=VenueId.ARCUS, leg=0)
    entropy_order = _snapshot(plan, clock, venue=VenueId.HYPERLIQUID, leg=1)
    arcus_sent = False

    async def _send_arcus() -> None:
        ex = _arcus(creds, clock, plan)
        try:
            await ex.submit_order(arcus_order)
        finally:
            await ex.aclose()

    try:
        asyncio.run(_send_arcus())
        arcus_sent = True
        guard = EnvironmentGuard(MAINNET_ENV)
        data = post_entropy_mainnet(
            guard, str(creds["hl_sk"]), _entropy_order(plan, entropy_order.client_order_id), _nonce(clock))
        counts = order_status_counts(data)
        if counts["errors"]:
            raise BusinessRejectError(VenueId.HYPERLIQUID, "entropy order was not accepted")
        return counts
    except Exception:
        if not arcus_sent:
            raise
        try:
            cancel_both(environ, clock)
        except Exception:
            pass
        raise PilotRefused("open failed after a partial send") from None


def cancel_both(environ: Mapping[str, str], clock: Clock) -> tuple[int, str]:
    """Cancel working Arcus orders and Entropy io orders, then describe any residual quantity."""
    creds = read_credentials(environ)
    try:
        arcus_result = asyncio.run(_arcus_cancel(creds, clock))
    except Exception:
        arcus_result = {"cancelled": 0, "failed": 1, "truncated": True}
    try:
        entropy_result = _entropy_cancel(creds, clock)
    except Exception:
        entropy_result = {"cancelled": 0, "failed": 1}
    try:
        arcus_body = asyncio.run(_arcus_positions(creds, clock))
    except Exception:
        arcus_body = None
    try:
        entropy_body = _entropy_positions(str(creds["hl_address"]))
    except Exception:
        entropy_body = None
    return shutdown_report(arcus_result, entropy_result, arcus_body, entropy_body)


def execute_emergency(environ: Mapping[str, str], clock: Clock) -> tuple[int, str]:
    return cancel_both(environ, clock)


__all__ = [
    "cancel_both", "execute_emergency", "fetch_pilot_books", "place_both", "post_entropy_info",
    "read_credentials",
]
