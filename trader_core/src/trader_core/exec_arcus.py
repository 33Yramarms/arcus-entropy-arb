"""Arcus Testnet execution adapter (Sprint 5B). Network I/O lives only here; signing is Ed25519 via PyNaCl.

Hosts (official docs.arcus.xyz, verified 2026-12-02): REST ``https://api.testnet.arcus.xyz``,
WS ``wss://api.testnet.arcus.xyz/v1/ws``. The mainnet host is denied by the default (testnet) EnvironmentGuard; Sprint 6C: only EnvironmentGuard("mainnet") with
the ARCUS_MAINNET profile URLs passed explicitly builds a mainnet adapter (``environment == "mainnet"``).

Signing (api-reference/authentication.md):
* Scheme 1 (place/cancel): compact key-sorted JSON of engine integers, no whitespace; ``ad`` lowercased.
* Scheme 2 (scheduleCancel): ``ed25519(timestamp + action + canonical_json(body))``.

Every network call re-checks EnvironmentGuard. ``dry_run=True`` signs locally and never opens a socket.
Credentials are constructor arguments (from env / .env in the smoke script) and are never logged.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Mapping
from urllib.parse import urlencode

from nacl.signing import SigningKey

from trader_core.clock import Clock
from trader_core.dec import ZERO, loads as dec_loads
from trader_core.exec_base import (BusinessRejectError, DeadManAck, EnvironmentGuard, ExecutionError,
                                   QueryResult, VenueBalance, VenuePosition, make_error)
from trader_core.models import Side, VenueId
from trader_core.oms import (EventKind, ExchangeEvent, FillReport, OrderSnapshot, OrderStatus,
                             TimeInForce, VenueOrderState)
from trader_core.registry import InstrumentRegistry

# Re-export name used by QueryResult in exec_base? OMS QueryResult is the protocol type.
# ExecutionAdapter.query_order returns OMS QueryResult.

TESTNET_REST = "https://api.testnet.arcus.xyz"
TESTNET_WS = "wss://api.testnet.arcus.xyz/v1/ws"
TIF_WIRE = {TimeInForce.GTT: (0, "GTT"), TimeInForce.FOK: (1, "FOK"),
            TimeInForce.IOC: (2, "IOC"), TimeInForce.POST_ONLY: (3, "ALO")}
REQUEST_TIMEOUT_S = 10
# Official GET /v1/openOrders and GET /v1/orders (docs.arcus.xyz, openapi-2026.12.01):
# default and maximum page size are both 1000. There is no clientId query filter.
# Page backwards with inclusive `to` (createdAt on openOrders, updatedAt on /v1/orders,
# epoch microseconds). Cap pages so a deep book cannot loop forever.
ARCUS_ORDERS_PAGE_LIMIT = 1000
ARCUS_ORDERS_MAX_PAGES = 10
ARCUS_FILLS_LIMIT_MAX = 1000  # official GET /v1/fills: default and max 1000 (silently clamped)
ARCUS_TIME_BOUND_MIN = 100_000_000_000_000  # official minimum for from/to (1e14 µs)


def _canonical_json(obj: Mapping[str, Any]) -> str:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=True)


def _to_int_exact(value: Decimal, step: Decimal, name: str) -> int:
    if step <= ZERO:
        raise BusinessRejectError(VenueId.ARCUS, f"{name}: non-positive step")
    q, rem = divmod(value, step)
    if rem != ZERO:
        raise BusinessRejectError(VenueId.ARCUS, f"{name} {value} is not a multiple of {step}")
    return int(q)


def arcus_scheme1_bytes(payload: Mapping[str, Any]) -> bytes:
    """Canonical Scheme 1 payload bytes (key-sorted, no whitespace)."""
    return _canonical_json(payload).encode("ascii")


def arcus_scheme2_bytes(timestamp_ns: str, action: str, body: Mapping[str, Any] | None) -> bytes:
    """Scheme 2: timestamp + action + canonical_json(body), no delimiters (official authentication.md)."""
    tail = _canonical_json(body) if body else ""
    return f"{timestamp_ns}{action}{tail}".encode("ascii")


class ArcusExecution:
    venue = VenueId.ARCUS
    environment = "testnet"

    def __init__(self, guard: EnvironmentGuard, clock: Clock, registry: InstrumentRegistry, *,
                 secret_hex: str, api_key_hex: str, address: str, account_index: int,
                 rest_url: str = TESTNET_REST, ws_url: str = TESTNET_WS, dry_run: bool = False,
                 request_timeout_s: int = REQUEST_TIMEOUT_S) -> None:
        guard.check_endpoint(self.venue, rest_url)
        guard.check_endpoint(self.venue, ws_url)
        # Sprint 6C: the adapter environment follows the guard ("testnet" default; "mainnet" only with
        # EnvironmentGuard("mainnet"), whose check_endpoint admits only the ARCUS_MAINNET host). The testnet defaults
        # above are refused by a mainnet guard, so a mainnet caller must pass the mainnet URLs explicitly.
        self.environment = "mainnet" if getattr(guard, "is_mainnet", False) else "testnet"
        self.guard, self.clock, self.registry = guard, clock, registry
        self.rest_url, self.ws_url = rest_url.rstrip("/"), ws_url
        self.dry_run = dry_run
        self.request_timeout_s = request_timeout_s
        self.account_index = account_index
        self.address = address.lower()
        self._api_key = api_key_hex.lower().removeprefix("0x")
        raw = bytes.fromhex(secret_hex.removeprefix("0x"))
        if len(raw) != 32:
            raise ValueError("Arcus Ed25519 secret must be 32 bytes hex")
        self._sk = SigningKey(raw)
        pub = bytes(self._sk.verify_key).hex()
        if pub != self._api_key:
            # allow constructing with a matching pair only — mismatch is a caller error, not a network call
            raise ValueError("the Arcus API key does not match the public half of the Arcus secret (values not logged)")
        self._session: Any = None
        self._ws: Any = None
        self._events: list[ExchangeEvent] = []
        self.signed: list[dict[str, Any]] = []          # dry-run / test inspection (no secrets)

    def __repr__(self) -> str:
        return f"ArcusExecution(dry_run={self.dry_run}, rest={self.rest_url!r})"

    def _sign(self, msg: bytes) -> str:
        return self._sk.sign(msg).signature.hex()

    def _ts_ns(self) -> int:
        return self.clock.now_ms() * 1_000_000

    def place_payload(self, order: OrderSnapshot, ts_ns: int) -> dict[str, Any]:
        listing = self.registry.listing(self.venue, order.request.canonical_symbol)
        if listing is None or listing.market_id is None:
            raise BusinessRejectError(self.venue, f"no Arcus market_id for {order.request.canonical_symbol}")
        tif_code, _tif_name = TIF_WIRE[order.request.tif]
        payload: dict[str, Any] = {
            "ad": self.address,
            "ai": self.account_index,
            "c": order.client_order_id,
            "ct": ts_ns,
            "g": order.request.expiry_ms * 1_000_000,          # expiry_ms -> nanoseconds
            "m": listing.market_id,
            "op": 1,
            "p": _to_int_exact(order.request.price, listing.tick_size, "price"),
            "q": _to_int_exact(order.request.qty, listing.lot_size, "qty"),
            "r": 1 if order.request.reduce_only else 0,
            "s": 0 if order.request.side is Side.BUY else 1,
            "t": tif_code,
            "v": 1,
        }
        return payload

    def cancel_payload(self, order: OrderSnapshot, ts_ns: int) -> dict[str, Any]:
        listing = self.registry.listing(self.venue, order.request.canonical_symbol)
        if listing is None or listing.market_id is None:
            raise BusinessRejectError(self.venue, f"no Arcus market_id for {order.request.canonical_symbol}")
        return {"ad": self.address, "ai": self.account_index, "c": order.client_order_id,
                "ct": ts_ns, "m": listing.market_id, "op": 2, "v": 1}

    def sign_place(self, order: OrderSnapshot, ts_ns: int | None = None) -> tuple[dict[str, Any], str, str]:
        ts = self._ts_ns() if ts_ns is None else ts_ns
        payload = self.place_payload(order, ts)
        sig = self._sign(arcus_scheme1_bytes(payload))
        listing = self.registry.listing(self.venue, order.request.canonical_symbol)
        assert listing is not None
        _, tif_name = TIF_WIRE[order.request.tif]
        body: dict[str, Any] = {
            "address": self.address,
            "marketId": listing.market_id,
            "accountIndex": self.account_index,
            "orderSide": "BUY" if order.request.side is Side.BUY else "SELL",
            "orderType": "LIMIT",
            "quantity": format(order.request.qty, "f"),
            "price": format(order.request.price, "f"),
            "timeInForce": tif_name,
            "goodTilTime": str(order.request.expiry_ms * 1000),   # epoch microseconds, string
            "timestamp": ts,
            "clientId": order.client_order_id,
            "clientTime": str(ts),
        }
        if order.request.reduce_only:
            body["reduceOnly"] = True
        rec = {"op": "placeOrder", "path": "/v1/placeOrder", "body": body, "timestamp": str(ts), "signature": sig}
        self.signed.append({k: rec[k] for k in rec if k != "signature"})
        return body, str(ts), sig

    def sign_cancel(self, order: OrderSnapshot, ts_ns: int | None = None) -> tuple[dict[str, Any], str, str]:
        ts = self._ts_ns() if ts_ns is None else ts_ns
        payload = self.cancel_payload(order, ts)
        sig = self._sign(arcus_scheme1_bytes(payload))
        listing = self.registry.listing(self.venue, order.request.canonical_symbol)
        assert listing is not None
        body: dict[str, Any] = {
            "kind": "clientId", "address": self.address, "marketId": listing.market_id,
            "accountIndex": self.account_index, "clientId": order.client_order_id,
        }
        rec = {"op": "cancelOrder", "path": "/v1/cancelOrder", "body": body, "timestamp": str(ts), "signature": sig}
        self.signed.append({k: rec[k] for k in rec if k != "signature"})
        return body, str(ts), sig

    def sign_cancel_ids(self, *, market_id: int, client_id: str, ts_ns: int | None = None) -> tuple[dict[str, Any], str, str]:
        """Scheme 1 cancel for one working order, without a registry listing."""
        if not isinstance(market_id, int) or isinstance(market_id, bool) or market_id < 0:
            raise BusinessRejectError(self.venue, "market id is not a usable int")
        if not isinstance(client_id, str) or not client_id:
            raise BusinessRejectError(self.venue, "client id is empty")
        ts = self._ts_ns() if ts_ns is None else ts_ns
        payload = {"ad": self.address, "ai": self.account_index, "c": client_id,
                   "ct": ts, "m": market_id, "op": 2, "v": 1}
        sig = self._sign(arcus_scheme1_bytes(payload))
        body: dict[str, Any] = {
            "kind": "clientId", "address": self.address, "marketId": market_id,
            "accountIndex": self.account_index, "clientId": client_id,
        }
        rec = {"op": "cancelOrder", "path": "/v1/cancelOrder", "body": body, "timestamp": str(ts)}
        self.signed.append(rec)
        return body, str(ts), sig

    def sign_schedule_cancel(self, deadline_ms: int | None, ts_ns: int | None = None) -> tuple[dict[str, Any], str, str]:
        ts = self._ts_ns() if ts_ns is None else ts_ns
        body: dict[str, Any] = {"address": self.address, "accountIndex": self.account_index}
        if deadline_ms is not None:
            body["time"] = deadline_ms * 1000                     # official: epoch microseconds
        sig = self._sign(arcus_scheme2_bytes(str(ts), "scheduleCancel", body))
        rec = {"op": "scheduleCancel", "path": "/v1/scheduleCancel", "body": body, "timestamp": str(ts)}
        self.signed.append(rec)
        return body, str(ts), sig

    def _headers(self, ts: str, sig: str) -> dict[str, str]:
        return {"Content-Type": "application/json", "X-API-Key": self._api_key,
                "X-Timestamp": ts, "X-Signature": sig}

    async def _request(self, method: str, path: str, *, body: dict[str, Any] | None = None,
                       headers: dict[str, str] | None = None, params: dict[str, str] | None = None) -> Any:
        if self.dry_run:
            raise RuntimeError("dry-run: Arcus network disabled")
        url = self.rest_url + path
        if params:
            url = url + "?" + urlencode(params)
        self.guard.check_endpoint(self.venue, url if "://" in self.rest_url else TESTNET_REST)
        try:
            import aiohttp
            if self._session is None:
                self._session = aiohttp.ClientSession()
            kw: dict[str, Any] = {"headers": headers or {}, "timeout": aiohttp.ClientTimeout(total=self.request_timeout_s)}
            if body is not None:
                kw["json"] = body
            async with self._session.request(method, url, **kw) as resp:
                text = await resp.text()
                retry_after = resp.headers.get("Retry-After")
                retry_ms = None
                if retry_after and retry_after.isdigit():
                    retry_ms = int(retry_after) * 1000
                try:
                    data = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    data = {"raw": text}
                if isinstance(data, dict) and data.get("retryAfterMs") is not None:
                    try:
                        retry_ms = int(data["retryAfterMs"])
                    except (TypeError, ValueError):
                        pass
                if resp.status >= 400:
                    raise make_error(self.venue, text[:300], http_status=resp.status, retry_after_ms=retry_ms)
                return data
        except ExecutionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise make_error(self.venue, f"{type(exc).__name__}: {exc}", exc=exc) from exc

    async def submit_order(self, order: OrderSnapshot) -> None:
        body, ts, sig = self.sign_place(order)
        if self.dry_run:
            return
        await self._request("POST", "/v1/placeOrder", body=body, headers=self._headers(ts, sig),
                            params={"address": self.address})

    async def cancel_order(self, order: OrderSnapshot) -> None:
        body, ts, sig = self.sign_cancel(order)
        if self.dry_run:
            return
        await self._request("POST", "/v1/cancelOrder", body=body, headers=self._headers(ts, sig),
                            params={"address": self.address})

    def _order_query_params(self, *, to_bound: int | None = None) -> dict[str, str]:
        params = {
            "address": self.address,
            "accountIndex": str(self.account_index),
            "limit": str(ARCUS_ORDERS_PAGE_LIMIT),
        }
        if to_bound is not None:
            params["to"] = str(to_bound)
        return params

    async def _collect_orders_by_client_id(self, path: str, client_order_id: str, *,
                                           page_field: str) -> list[dict[str, Any]]:
        """Page an official public list endpoint, matching ``clientId`` locally.

        Official OpenAPI has no ``clientId`` filter on ``GET /v1/openOrders`` or
        ``GET /v1/orders``. Bounds are inclusive, so pages overlap — dedupe by
        ``orderId`` as the docs require.
        """
        headers = {"X-API-Key": self._api_key}
        matches: list[dict[str, Any]] = []
        seen: set[str] = set()
        to_bound: int | None = None
        for _ in range(ARCUS_ORDERS_MAX_PAGES):
            data = await self._request("GET", path, params=self._order_query_params(to_bound=to_bound),
                                       headers=headers)
            rows = _order_rows(data)
            for row in rows:
                oid = row.get("orderId")
                if oid is not None:
                    key = str(oid)
                    if key in seen:
                        continue
                    seen.add(key)
                if row.get("clientId") == client_order_id:
                    matches.append(row)
            if len(rows) < ARCUS_ORDERS_PAGE_LIMIT:
                break
            oldest = _oldest_time(rows, page_field)
            if oldest is None or (to_bound is not None and oldest >= to_bound):
                break
            to_bound = oldest
        return matches

    async def query_order(self, client_order_id: str) -> QueryResult:
        """Look up an order by OMS ``clientId``.

        Try official ``GET /v1/openOrders`` first (working orders). If no match,
        fall back to official ``GET /v1/orders?address=...`` (history, including
        CANCELED / FILLED). Several rows may share a reused ``clientId``: pick
        the one with the greatest ``sequenceNumber``, then ``updatedAt``.
        """
        if self.dry_run:
            return QueryResult(found=None)
        matches = await self._collect_orders_by_client_id(
            "/v1/openOrders", client_order_id, page_field="createdAt")
        if not matches:
            matches = await self._collect_orders_by_client_id(
                "/v1/orders", client_order_id, page_field="updatedAt")
        row = _pick_latest_client_id(matches)
        return QueryResult(found=None if row is None else _arcus_order_state(client_order_id, row))

    async def poll_events(self, now_ms: int) -> list[ExchangeEvent]:
        ev, self._events = self._events, []
        return ev

    def ingest_ws_frame(self, frame: Mapping[str, Any]) -> list[ExchangeEvent]:
        """Parse a private WS orders / userFills frame (documented channel payloads). No network."""
        evs = _parse_arcus_ws(frame)
        self._events.extend(evs)
        return evs

    async def list_open_order_rows(self) -> tuple[list[dict[str, Any]], bool]:
        """Working orders and whether the page cap was hit before the book was exhausted."""
        if self.dry_run:
            raise RuntimeError("dry-run: Arcus network disabled")
        headers = {"X-API-Key": self._api_key}
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        to_bound: int | None = None
        truncated = False
        for _page in range(ARCUS_ORDERS_MAX_PAGES):
            data = await self._request(
                "GET", "/v1/openOrders", params=self._order_query_params(to_bound=to_bound), headers=headers)
            page = _order_rows(data)
            for row in page:
                key = str(row.get("orderId") or "") or f"{row.get('clientId')}:{row.get('marketId')}"
                if key in seen:
                    continue
                seen.add(key)
                found.append(row)
            if len(page) < ARCUS_ORDERS_PAGE_LIMIT:
                break
            oldest = _oldest_time(page, "createdAt")
            if oldest is None or oldest == to_bound:
                truncated = True
                break
            to_bound = oldest
        else:
            truncated = True
        return found, truncated

    async def cancel_open_orders(self) -> dict[str, Any]:
        """Cancel every working order on this account. Dry-run never opens a socket."""
        rows, truncated = await self.list_open_order_rows()
        cancelled = 0
        failed = 0
        for row in rows:
            client = row.get("clientId")
            market = _row_int(row, "marketId")
            if not isinstance(client, str) or not client or market is None:
                failed += 1
                continue
            body, ts, sig = self.sign_cancel_ids(market_id=market, client_id=client)
            try:
                await self._request("POST", "/v1/cancelOrder", body=body, headers=self._headers(ts, sig),
                                    params={"address": self.address})
                cancelled += 1
            except ExecutionError:
                failed += 1
        return {"cancelled": cancelled, "failed": failed, "truncated": truncated, "seen": len(rows)}

    async def fetch_positions_body(self) -> Any:
        """Raw positions payload. A missing size is left for the caller; this does not invent zero."""
        if self.dry_run:
            raise RuntimeError("dry-run: Arcus network disabled")
        return await self._request("GET", "/v1/positions", params={"address": self.address},
                                   headers={"X-API-Key": self._api_key})

    async def query_positions(self) -> tuple[VenuePosition, ...]:
        if self.dry_run:
            return ()
        data = await self._request("GET", "/v1/positions", params={"address": self.address},
                                   headers={"X-API-Key": self._api_key})
        out: list[VenuePosition] = []
        rows = data.get("positions", data) if isinstance(data, dict) else data
        if isinstance(rows, dict):
            rows = list(rows.values())
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict) or "size" not in row:
                    continue
                entry = row.get("averageEntryPrice")
                out.append(VenuePosition(self.venue, str(row.get("marketDisplayName", "")),
                                         Decimal(str(row["size"])),
                                         Decimal(str(entry)) if entry not in (None, "") else None))
        return tuple(out)

    async def query_balances(self) -> tuple[VenueBalance, ...]:
        if self.dry_run:
            return ()
        data = await self._request("GET", "/v1/account", params={"address": self.address},
                                   headers={"X-API-Key": self._api_key})
        if not isinstance(data, dict):
            return ()
        # official: equity, freeCollateral are decimal strings in quote currency (USDG collateral)
        eq, free = data.get("equity"), data.get("freeCollateral")
        if eq is None or free is None:
            return ()
        return (VenueBalance(self.venue, "USDG", Decimal(str(eq)), Decimal(str(free))),)

    async def query_fills(self, *, market: str | None = None, limit: int = 100) -> tuple[FillReport, ...]:
        """Official ``GET /v1/fills?address=...`` (no auth header per docs; openapi-2026.12.01).

        Returns :func:`parse_arcus_fills` rows keyed by the venue ``orderId`` (REST fills carry no
        ``clientId`` — that field is documented as streaming-only). Dry-run returns ``()``.
        """
        if self.dry_run:
            return ()
        params = {"address": self.address, "accountIndex": str(self.account_index),
                  "limit": str(max(1, min(int(limit), ARCUS_FILLS_LIMIT_MAX)))}
        if market:
            params["market"] = market
        data = await self._request("GET", "/v1/fills", params=params)
        return parse_arcus_fills(data)

    async def set_dead_man_switch(self, deadline_ms: int | None) -> DeadManAck:
        body, ts, sig = self.sign_schedule_cancel(deadline_ms)
        if self.dry_run:
            return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())
        await self._request("POST", "/v1/scheduleCancel", body=body, headers=self._headers(ts, sig),
                            params={"address": self.address})
        return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


def _order_rows(data: Any) -> list[dict[str, Any]]:
    rows = data.get("orders", data) if isinstance(data, dict) else data
    if isinstance(rows, list):
        return [r for r in rows if isinstance(r, dict)]
    return []


def _row_int(row: Mapping[str, Any], key: str) -> int | None:
    raw = row.get(key)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _oldest_time(rows: list[Mapping[str, Any]], field: str) -> int | None:
    vals = [v for v in (_row_int(r, field) for r in rows) if v is not None and v >= ARCUS_TIME_BOUND_MIN]
    return min(vals) if vals else None


def _pick_latest_client_id(rows: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Among already-matched rows, pick max sequenceNumber then updatedAt."""
    if not rows:
        return None
    def _key(row: Mapping[str, Any]) -> tuple[int, int]:
        seq = _row_int(row, "sequenceNumber")
        upd = _row_int(row, "updatedAt")
        return (-1 if seq is None else seq, -1 if upd is None else upd)
    return max(rows, key=_key)  # type: ignore[arg-type]


def _arcus_filled_qty(row: Mapping[str, Any]) -> Decimal:
    # Official schema field is filledSize (originalSize − remainingSize). filledQty is
    # not in the official OpenAPI; accepted only if a body still carries it.
    if row.get("filledSize") not in (None, ""):
        return Decimal(str(row["filledSize"]))
    if row.get("filledQty") not in (None, ""):
        return Decimal(str(row["filledQty"]))
    if row.get("originalSize") not in (None, "") and row.get("remainingSize") not in (None, ""):
        return Decimal(str(row["originalSize"])) - Decimal(str(row["remainingSize"]))
    return ZERO


def _arcus_order_state(cid: str, row: Mapping[str, Any]) -> VenueOrderState:
    raw = str(row.get("status", "")).upper()
    status = {"OPEN": OrderStatus.ACKED, "UNTRIGGERED": OrderStatus.ACKED,
              "PARTIALLY_FILLED": OrderStatus.PARTIALLY_FILLED,
              "FILLED": OrderStatus.FILLED, "CANCELED": OrderStatus.CANCELED, "CANCELLED": OrderStatus.CANCELED,
              "REJECTED": OrderStatus.REJECTED,
              "LIQUIDATED": OrderStatus.CANCELED, "ADL": OrderStatus.CANCELED}.get(raw, OrderStatus.ACKED)
    filled = _arcus_filled_qty(row)
    oid = row.get("orderId")
    return VenueOrderState(cid, status, filled, (), exchange_order_id=None if oid is None else str(oid), reason=raw)


def _parse_arcus_ws(frame: Mapping[str, Any]) -> list[ExchangeEvent]:
    evs: list[ExchangeEvent] = []
    if frame.get("type") in ("subscribed", "unsubscribed", "degraded", "error"):
        return evs
    channel = frame.get("channel") or frame.get("type")
    data = frame.get("data") or frame.get("contents") or frame
    if isinstance(data, Mapping):
        if data.get("isSnapshot") is True:
            return evs
        if isinstance(data.get("fills"), list):
            rows = data["fills"]
        else:
            rows = [data]
    elif isinstance(data, list):
        rows = data
    else:
        rows = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        cid = row.get("clientId")
        if not cid:
            continue
        ts = row.get("updatedAt") or row.get("createdAt") or row.get("time") or 0
        try:
            ts_int = int(ts)
            ts_ms = ts_int // 1000 if ts_int > 10**12 else ts_int
        except (TypeError, ValueError):
            ts_ms = 0
        status = str(row.get("status", "")).upper()
        if ("fill" in str(channel).lower() or "tradeId" in row) and str(channel).lower() != "orders":
            qty = row.get("size") or row.get("fillQty") or row.get("filledSize") or row.get("quantity")
            px = row.get("price") or row.get("fillPrice")
            fee = row.get("fee") or "0"
            if qty is not None and px is not None:
                try:
                    role = str(row.get("role") or row.get("liquidity") or "").lower()
                    liq = "maker" if role == "maker" or row.get("isMaker") else "taker"
                    fill = FillReport(VenueId.ARCUS, str(row.get("tradeId") or row.get("id") or cid),
                                      str(cid), Decimal(str(qty)), Decimal(str(px)), Decimal(str(fee)),
                                      liq, ts_ms)
                    evs.append(ExchangeEvent(EventKind.FILL, VenueId.ARCUS, str(cid), ts_ms, fill=fill,
                                             exchange_order_id=row.get("orderId")))
                    continue
                except Exception:  # noqa: BLE001 — skip unverified / unparsable fill shapes
                    pass
        rej = str(row.get("rejectionReason", "")).upper()
        if status == "REJECTED" and rej == "EXPIRED":
            kind = EventKind.EXPIRED
        else:
            kind = {"CANCELED": EventKind.CANCELED, "CANCELLED": EventKind.CANCELED,
                    "MARGIN_CANCELED": EventKind.CANCELED, "REJECTED": EventKind.REJECT,
                    "EXPIRED": EventKind.EXPIRED, "OPEN": EventKind.ACK}.get(status)
        if kind is not None:
            evs.append(ExchangeEvent(kind, VenueId.ARCUS, str(cid), ts_ms, exchange_order_id=row.get("orderId"),
                                     reason=rej or status))
    return evs



def parse_arcus_fills(body: Any) -> tuple[FillReport, ...]:
    """Parse official ``GetFillsResponse.fills[]`` (unified ``fill`` schema, openapi-2026.12.01).

    Only required, documented fields are read: ``tradeId``, ``orderId``, ``size``, ``price``, ``fee``,
    ``role`` (MAKER / TAKER), ``createdAt`` (epoch microseconds). ``FillReport.client_order_id`` is the
    venue ``orderId``: REST fills have no ``clientId`` (streaming-only per the schema), so the caller
    maps ``orderId`` back to its OMS id. ``fee`` is a decimal string in quote currency.
    Rows missing a required field, or with a non-positive size / price, are skipped.
    """
    rows = body.get("fills") if isinstance(body, Mapping) else body
    if not isinstance(rows, list):
        return ()
    out: list[FillReport] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if any(row.get(k) in (None, "") for k in ("tradeId", "orderId", "size", "price", "fee", "createdAt")):
            continue
        try:
            qty, px, fee = Decimal(str(row["size"])), Decimal(str(row["price"])), Decimal(str(row["fee"]))
            ts_ms = int(row["createdAt"]) // 1000
        except (ArithmeticError, TypeError, ValueError):
            continue
        if qty <= ZERO or px <= ZERO:
            continue
        role = str(row.get("role", "")).upper()
        out.append(FillReport(VenueId.ARCUS, str(row["tradeId"]), str(row["orderId"]), qty, px, fee,
                              "maker" if role == "MAKER" else "taker", ts_ms))
    return tuple(out)


def fetch_public_json(url: str, *, guard: EnvironmentGuard, timeout_s: int = 10) -> Any:
    """Unauthenticated GET of a documented Arcus *testnet* URL. Never a mainnet host."""
    from urllib.request import Request, urlopen
    guard.check_endpoint(VenueId.ARCUS, url)
    req = Request(url, method="GET", headers={"User-Agent": "trader-core-testnet-smoke"})
    with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — host already EnvironmentGuard-checked
        raw = resp.read()
    return dec_loads(raw) if raw else {}


def parse_bbo_top(body: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
    """Best bid/ask from official GET /v1/bbo/{market}: ``(bestBid.price, bestAsk.price)``."""
    bid_row, ask_row = body.get("bestBid"), body.get("bestAsk")
    if not isinstance(bid_row, Mapping) or not isinstance(ask_row, Mapping):
        raise ExecutionError(VenueId.ARCUS, "official BBO is missing bestBid or bestAsk")
    bid, ask = Decimal(str(bid_row["price"])), Decimal(str(ask_row["price"]))
    if bid <= ZERO or ask <= ZERO:
        raise ExecutionError(VenueId.ARCUS, "official BBO has a non-positive bid or ask")
    return bid, ask


def parse_bbo_mid(body: Mapping[str, Any]) -> Decimal:
    """Book mid from official GET /v1/bbo/{market}: (bestBid.price + bestAsk.price) / 2."""
    bid, ask = parse_bbo_top(body)
    return (bid + ask) / 2


def parse_book_top_from_levels(contents: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
    """Best bid/ask from official L2 / WS baseline contents: bids/asks as [price, size] strings."""
    bids, asks = contents.get("bids") or [], contents.get("asks") or []
    if not bids or not asks:
        raise ExecutionError(VenueId.ARCUS, "baseline book is missing bids or asks")
    bid = Decimal(str(bids[0][0]))
    ask = Decimal(str(asks[0][0]))
    if bid <= ZERO or ask <= ZERO:
        raise ExecutionError(VenueId.ARCUS, "baseline book has a non-positive bid or ask")
    return bid, ask


def parse_book_mid_from_levels(contents: Mapping[str, Any]) -> Decimal:
    """Book mid from official L2 / WS baseline contents: bids/asks as [price, size] strings."""
    bid, ask = parse_book_top_from_levels(contents)
    return (bid + ask) / 2


def fetch_markets(guard: EnvironmentGuard, rest_url: str = TESTNET_REST,
                  market: str | None = "BTC-USD", timeout_s: int = 10) -> Any:
    """GET official /v1/markets (optionally ?market=). Testnet host only."""
    url = rest_url.rstrip("/") + "/v1/markets"
    if market:
        url = url + "?" + urlencode({"market": market})
    return fetch_public_json(url, guard=guard, timeout_s=timeout_s)


def fetch_bbo(guard: EnvironmentGuard, rest_url: str = TESTNET_REST,
              market: str = "BTC-USD", timeout_s: int = 10) -> tuple[Decimal, tuple[Decimal, Decimal]]:
    """Official public BBO: mid and ``(best_bid, best_ask)`` from GET /v1/bbo/{market}."""
    body = fetch_public_json(rest_url.rstrip("/") + "/v1/bbo/" + market, guard=guard, timeout_s=timeout_s)
    top = parse_bbo_top(body)
    return (top[0] + top[1]) / 2, top


def fetch_bbo_mid(guard: EnvironmentGuard, rest_url: str = TESTNET_REST,
                  market: str = "BTC-USD", timeout_s: int = 10) -> Decimal:
    """Official documented public mid: GET /v1/bbo/{market} on the testnet host."""
    mid, _top = fetch_bbo(guard, rest_url, market, timeout_s=timeout_s)
    return mid


def fetch_ws_baseline(guard: EnvironmentGuard, ws_url: str = TESTNET_WS,
                      market: str = "BTC-USD", *, n_levels: int = 5,
                      timeout_s: int = 10) -> tuple[Decimal, tuple[Decimal, Decimal]]:
    """First ``subscribed`` baseline on the official public testnet WS (no auth).

    Returns ``(mid, (best_bid, best_ask))`` from the snapshot levels.
    """
    import asyncio
    import websockets

    guard.check_endpoint(VenueId.ARCUS, ws_url)
    sub = {"type": "subscribe", "channel": "l2OrderbookUpdates", "id": market, "nLevels": n_levels}

    async def _once() -> tuple[Decimal, tuple[Decimal, Decimal]]:
        async with websockets.connect(ws_url, open_timeout=timeout_s, close_timeout=5) as ws:
            await ws.send(json.dumps(sub, separators=(",", ":"), ensure_ascii=True))
            for _ in range(8):
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
                if isinstance(raw, (bytes, bytearray)):
                    raw = raw.decode("utf-8")
                frame = dec_loads(raw) if isinstance(raw, str) else raw
                if not isinstance(frame, Mapping):
                    continue
                typ, ch = frame.get("type"), frame.get("channel")
                if typ == "subscribed" and ch in ("l2OrderbookUpdates", "l2Orderbook"):
                    top = parse_book_top_from_levels(frame.get("contents") or {})
                    return (top[0] + top[1]) / 2, top
                if typ == "error":
                    raise ExecutionError(VenueId.ARCUS, f"public WS error: {frame}")
        raise ExecutionError(VenueId.ARCUS, "no baseline orderbook frame on the official public WS")

    return asyncio.run(_once())


def fetch_ws_baseline_mid(guard: EnvironmentGuard, ws_url: str = TESTNET_WS,
                          market: str = "BTC-USD", *, n_levels: int = 5,
                          timeout_s: int = 10) -> Decimal:
    """First ``subscribed`` baseline mid on the official public testnet WS (no auth)."""
    mid, _top = fetch_ws_baseline(guard, ws_url, market, n_levels=n_levels, timeout_s=timeout_s)
    return mid


__all__ = ["TESTNET_REST", "TESTNET_WS", "ArcusExecution", "parse_arcus_fills", "arcus_scheme1_bytes", "arcus_scheme2_bytes",
           "fetch_bbo", "fetch_bbo_mid", "fetch_markets", "fetch_public_json", "fetch_ws_baseline",
           "fetch_ws_baseline_mid", "parse_bbo_mid", "parse_bbo_top", "parse_book_mid_from_levels",
           "parse_book_top_from_levels"]
