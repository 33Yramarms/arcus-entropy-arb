"""Lighter Testnet execution adapter (Sprint 5B). Official signing is injected, never bundled as a shared-object.

Hosts (official docs.lighter.xyz environments, verified 2026-12-02): REST ``https://api.testnet.lighter.xyz``,
WS ``wss://api.testnet.lighter.xyz/stream``, chain ID **300**. Mainnet hosts and chain 304 / 466324 are
hard-denied by EnvironmentGuard.

The official Python SDK "uses a binary for the signer; the code is in the lighter-go public repo" and "the
same signer ships as a C shared library (``shared-object`` / ``.dylib`` / ``.dll``)". That is **not** a well-known
pure-Python library. This module therefore talks only to an injectable :class:`LighterSigner` protocol.

* We do **not** ship, download, or ``C-types``-load a ``shared-object``. The static guard's no-``shared-object`` / no-C-types /
  no-C-FFI rule stays in force.
* :class:`OfficialLighterSigner` is a documented stub that raises :class:`OfficialSignerNotAvailable`
  explaining the license / security boundary. The operator may later inject a signer they have reviewed.
* Tests and ``--dry-run-sign`` use a fake signer (or report that no official signer is injected).
* Nonce and ``client_order_index`` come from the OMS persisted cursors (``1 <= index <= 2**48-1``).
* Scheduled cancel-all uses a **separate, non-whitelisted** API-key slot (official 71003 rule).

``dry_run=True`` builds the unsigned payload and calls the injected signer locally; it never opens a socket.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Mapping, Protocol, runtime_checkable

from trader_core.clock import Clock
from trader_core.dec import ZERO
from trader_core.exec_base import (BusinessRejectError, DeadManAck, EnvironmentGuard, ExecutionError,
                                   QueryResult, VenueBalance, VenuePosition, make_error)
from trader_core.models import Side, VenueId
from trader_core.oms import EventKind, ExchangeEvent, FillReport, LIGHTER_MAX_NONCE, OrderSnapshot, TimeInForce
from trader_core.registry import InstrumentRegistry

TESTNET_REST = "https://api.testnet.lighter.xyz"
TESTNET_WS = "wss://api.testnet.lighter.xyz/stream"
TESTNET_CHAIN_ID = 300
REQUEST_TIMEOUT_S = 10
# Official lighter-go constants.go (copied into docs_snapshot/lighter_go_constants_cancel_all_20261202.go)
TX_L2_CREATE_ORDER = 14
TX_L2_CANCEL_ORDER = 15
TX_L2_CANCEL_ALL_ORDERS = 16
# Official wasm-signer.md / signing-transactions.md enums
TIF_WIRE = {TimeInForce.IOC: 0, TimeInForce.GTT: 1, TimeInForce.POST_ONLY: 2}
ORDER_TYPE_LIMIT = 0
ORDER_TYPE_MARKET = 1


class OfficialSignerNotAvailable(RuntimeError):
    """The official Lighter signer was not injected (binary shared-object is intentionally not bundled)."""


@runtime_checkable
class LighterSigner(Protocol):
    """Injectable official (or fake) signer. Implementations must not live in Sans-I/O core modules."""

    def sign_create_order(self, *, market_index: int, client_order_index: int, base_amount: int, price: int,
                          is_ask: int, order_type: int, time_in_force: int, reduce_only: int, trigger_price: int,
                          order_expiry: int, nonce: int, api_key_index: int, account_index: int) -> str: ...

    def sign_cancel_order(self, *, market_index: int, order_index: int, nonce: int,
                          api_key_index: int, account_index: int) -> str: ...

    def sign_cancel_all_orders(self, *, time_in_force: int, time: int, cancel_all_market_index: int,
                               nonce: int, api_key_index: int, account_index: int) -> str: ...


class OfficialLighterSigner:
    """Stub for the official lighter-go / WASM / C-shared-library signer.

    Security / license boundary (reported in the Sprint 5B notes, not silently waived):
    * Upstream ships a C shared library (``shared-object`` / ``.dylib`` / ``.dll``) and a WASM build.
    * Loading it would require ``C-types`` / a bundled binary, both of which this repo's static guard forbids.
    * License of lighter-go should be reviewed by the operator before any future exception is granted.
    * Until then, inject a :class:`LighterSigner` you control, or use ``--dry-run-sign`` with a fake signer.
    """

    def _raise(self) -> str:
        raise OfficialSignerNotAvailable(
            "Official Lighter signer is not bundled (C shared library / WASM from elliottech/lighter-go). "
            "Inject a LighterSigner; the static guard's no-shared-object / no-C-types rule is unchanged."
        )

    def sign_create_order(self, **kwargs: Any) -> str:
        return self._raise()

    def sign_cancel_order(self, **kwargs: Any) -> str:
        return self._raise()

    def sign_cancel_all_orders(self, **kwargs: Any) -> str:
        return self._raise()


class RecordingSigner:
    """Test / dry-run signer: records the exact argument dict and returns a deterministic placeholder tx_info."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _rec(self, name: str, args: dict[str, Any]) -> str:
        self.calls.append((name, dict(args)))
        return json.dumps({"fake": name, **{k: v for k, v in args.items()}}, separators=(",", ":"), sort_keys=True)

    def sign_create_order(self, **kwargs: Any) -> str:
        return self._rec("sign_create_order", kwargs)

    def sign_cancel_order(self, **kwargs: Any) -> str:
        return self._rec("sign_cancel_order", kwargs)

    def sign_cancel_all_orders(self, **kwargs: Any) -> str:
        return self._rec("sign_cancel_all_orders", kwargs)


def _to_int_exact(value: Decimal, step: Decimal, name: str) -> int:
    if step <= ZERO:
        raise BusinessRejectError(VenueId.LIGHTER, f"{name}: non-positive step")
    q, rem = divmod(value, step)
    if rem != ZERO:
        raise BusinessRejectError(VenueId.LIGHTER, f"{name} {value} is not a multiple of {step}")
    return int(q)


class LighterExecution:
    venue = VenueId.LIGHTER
    environment = "testnet"

    def __init__(self, guard: EnvironmentGuard, clock: Clock, registry: InstrumentRegistry, *,
                 signer: LighterSigner, account_index: int, api_key_index: int,
                 dms_key_index: int, rest_url: str = TESTNET_REST, ws_url: str = TESTNET_WS,
                 chain_id: int = TESTNET_CHAIN_ID, dry_run: bool = False,
                 request_timeout_s: int = REQUEST_TIMEOUT_S) -> None:
        guard.check_endpoint(self.venue, rest_url)
        guard.check_endpoint(self.venue, ws_url)
        guard.check_chain_id(self.venue, chain_id)
        if dms_key_index == api_key_index:
            raise ValueError("Lighter dms_key_index must differ from api_key_index (official 71003 rule)")
        self.guard, self.clock, self.registry = guard, clock, registry
        self.signer = signer
        self.account_index = account_index
        self.api_key_index = api_key_index
        self.dms_key_index = dms_key_index
        self.rest_url, self.ws_url, self.chain_id = rest_url.rstrip("/"), ws_url, chain_id
        self.dry_run = dry_run
        self.request_timeout_s = request_timeout_s
        self._session: Any = None
        self._events: list[ExchangeEvent] = []
        self.signed: list[dict[str, Any]] = []

    def __repr__(self) -> str:
        return f"LighterExecution(dry_run={self.dry_run}, chain_id={self.chain_id}, rest={self.rest_url!r})"

    def _market(self, order: OrderSnapshot) -> int:
        listing = self.registry.listing(self.venue, order.request.canonical_symbol)
        if listing is None or listing.market_id is None:
            raise BusinessRejectError(self.venue, f"no Lighter market_id for {order.request.canonical_symbol}")
        return listing.market_id

    def _ints(self, order: OrderSnapshot) -> tuple[int, int]:
        listing = self.registry.listing(self.venue, order.request.canonical_symbol)
        assert listing is not None
        return (_to_int_exact(order.request.qty, listing.lot_size, "qty"),
                _to_int_exact(order.request.price, listing.tick_size, "price"))

    def _require_nonce(self, order: OrderSnapshot) -> tuple[int, int]:
        if order.nonce is None or order.client_order_index is None:
            raise BusinessRejectError(self.venue, "OMS must allocate Lighter nonce and client_order_index before submit")
        if not (1 <= order.client_order_index <= LIGHTER_MAX_NONCE):
            raise BusinessRejectError(self.venue, f"client_order_index {order.client_order_index} outside 1..2^48-1")
        if not (0 <= order.nonce <= LIGHTER_MAX_NONCE):
            raise BusinessRejectError(self.venue, f"nonce {order.nonce} outside 0..2^48-1")
        return order.nonce, order.client_order_index

    def sign_create(self, order: OrderSnapshot) -> dict[str, Any]:
        nonce, coi = self._require_nonce(order)
        if order.request.tif is TimeInForce.FOK:
            raise BusinessRejectError(self.venue, "Lighter has no FOK time-in-force")
        base, px = self._ints(order)
        tx_info = self.signer.sign_create_order(
            market_index=self._market(order), client_order_index=coi, base_amount=base, price=px,
            is_ask=0 if order.request.side is Side.BUY else 1,
            order_type=ORDER_TYPE_LIMIT, time_in_force=TIF_WIRE[order.request.tif],
            reduce_only=1 if order.request.reduce_only else 0, trigger_price=0,
            order_expiry=0 if order.request.tif is TimeInForce.IOC else int(order.request.expiry_ms),
            nonce=nonce, api_key_index=self.api_key_index, account_index=self.account_index,
        )
        rec = {"txType": TX_L2_CREATE_ORDER, "txInfo": tx_info, "nonce": nonce, "client_order_index": coi}
        self.signed.append({k: rec[k] for k in rec if k != "txInfo"})
        return rec

    def sign_cancel(self, order: OrderSnapshot) -> dict[str, Any]:
        nonce = order.cancel_nonce if order.cancel_nonce is not None else order.nonce
        if nonce is None or order.client_order_index is None:
            raise BusinessRejectError(self.venue, "OMS must allocate a Lighter cancel nonce")
        tx_info = self.signer.sign_cancel_order(
            market_index=self._market(order), order_index=order.client_order_index, nonce=nonce,
            api_key_index=self.api_key_index, account_index=self.account_index,
        )
        rec = {"txType": TX_L2_CANCEL_ORDER, "txInfo": tx_info, "nonce": nonce}
        self.signed.append({k: rec[k] for k in rec if k != "txInfo"})
        return rec

    def sign_schedule_cancel(self, deadline_ms: int | None, nonce: int) -> dict[str, Any]:
        # Official: TIF 0 immediate, 1 scheduled (time in ms), 2 abort; market 255 = all markets.
        if deadline_ms is None:
            tif, time_ms = 2, 0
        else:
            tif, time_ms = 1, int(deadline_ms)
        tx_info = self.signer.sign_cancel_all_orders(
            time_in_force=tif, time=time_ms, cancel_all_market_index=255, nonce=nonce,
            api_key_index=self.dms_key_index, account_index=self.account_index,
        )
        rec = {"txType": TX_L2_CANCEL_ALL_ORDERS, "txInfo": tx_info, "nonce": nonce,
               "api_key_index": self.dms_key_index, "timeInForce": tif, "time": time_ms}
        self.signed.append({k: rec[k] for k in rec if k != "txInfo"})
        return rec

    async def _send_tx(self, rec: Mapping[str, Any]) -> Any:
        if self.dry_run:
            raise RuntimeError("dry-run: Lighter network disabled")
        self.guard.check_endpoint(self.venue, self.rest_url)
        self.guard.check_chain_id(self.venue, self.chain_id)
        try:
            import aiohttp
            if self._session is None:
                self._session = aiohttp.ClientSession()
            # official signing-transactions.md: POST /api/v1/sendTx with txType + txInfo
            async with self._session.post(self.rest_url + "/api/v1/sendTx",
                                          json={"txType": rec["txType"], "txInfo": rec["txInfo"]},
                                          timeout=aiohttp.ClientTimeout(total=self.request_timeout_s)) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise make_error(self.venue, text[:300], http_status=resp.status)
                try:
                    data = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    data = {"raw": text}
                if isinstance(data, dict) and data.get("code") not in (None, 200, "200"):
                    raise make_error(self.venue, text[:300], code=data.get("code"), http_status=resp.status)
                return data
        except ExecutionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise make_error(self.venue, f"{type(exc).__name__}: {exc}", exc=exc) from exc

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        if self.dry_run:
            raise RuntimeError("dry-run: Lighter network disabled")
        self.guard.check_endpoint(self.venue, self.rest_url)
        try:
            import aiohttp
            if self._session is None:
                self._session = aiohttp.ClientSession()
            async with self._session.get(self.rest_url + path, params=params,
                                         timeout=aiohttp.ClientTimeout(total=self.request_timeout_s)) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise make_error(self.venue, text[:300], http_status=resp.status)
                return json.loads(text) if text else {}
        except ExecutionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise make_error(self.venue, f"{type(exc).__name__}: {exc}", exc=exc) from exc

    async def submit_order(self, order: OrderSnapshot) -> None:
        rec = self.sign_create(order)
        if self.dry_run:
            return
        await self._send_tx(rec)

    async def cancel_order(self, order: OrderSnapshot) -> None:
        rec = self.sign_cancel(order)
        if self.dry_run:
            return
        await self._send_tx(rec)

    async def query_order(self, client_order_id: str) -> QueryResult:
        if self.dry_run:
            return QueryResult(found=None, next_nonce=None)
        # official wasm-signer.md: GET /api/v1/nextNonce
        data = await self._get("/api/v1/nextNonce",
                               {"account_index": str(self.account_index), "api_key_index": str(self.api_key_index)})
        nxt = data.get("next_nonce") if isinstance(data, dict) else None
        try:
            nxt_i = int(nxt) if nxt is not None else None
        except (TypeError, ValueError):
            nxt_i = None
        # accountActiveOrders path is mentioned in official signing docs by name; the exact REST path/schema
        # for a single-order lookup is TODO: VERIFY_FROM_DOCS. We return next_nonce when present.
        return QueryResult(found=None, next_nonce=nxt_i)

    async def poll_events(self, now_ms: int) -> list[ExchangeEvent]:
        ev, self._events = self._events, []
        return ev

    def ingest_ws_frame(self, frame: Mapping[str, Any]) -> list[ExchangeEvent]:
        evs = _parse_lighter_ws(frame)
        self._events.extend(evs)
        return evs

    async def query_positions(self) -> tuple[VenuePosition, ...]:
        # Official account-data path/schema was not in the pages snapshotted for Sprint 5B.
        # TODO: VERIFY_FROM_DOCS (docs.lighter.xyz developers/integration-guides/account-data.md).
        if self.dry_run:
            return ()
        raise BusinessRejectError(self.venue, "TODO: VERIFY_FROM_DOCS Lighter account/position REST path")

    async def query_balances(self) -> tuple[VenueBalance, ...]:
        if self.dry_run:
            return ()
        raise BusinessRejectError(self.venue, "TODO: VERIFY_FROM_DOCS Lighter account/balance REST path")

    async def set_dead_man_switch(self, deadline_ms: int | None, *, nonce: int | None = None) -> DeadManAck:
        n = 0 if nonce is None else nonce
        rec = self.sign_schedule_cancel(deadline_ms, n)
        if self.dry_run:
            return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())
        await self._send_tx(rec)
        return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


def _parse_lighter_ws(frame: Mapping[str, Any]) -> list[ExchangeEvent]:
    evs: list[ExchangeEvent] = []
    data = frame.get("data") or frame
    rows = data if isinstance(data, list) else ([data["orders"]] if isinstance(data, dict) and "orders" in data else [data])
    if rows and isinstance(rows[0], list):
        rows = rows[0]
    for row in rows:
        if not isinstance(row, dict):
            continue
        cid = row.get("client_order_index") or row.get("clientOrderIndex")
        if cid is None:
            continue
        cid_s = str(cid)
        ts = int(row.get("timestamp") or row.get("time") or 0)
        if "price" in row and ("filled_base_amount" in row or "base_amount" in row) and row.get("is_trade"):
            try:
                qty = Decimal(str(row.get("filled_base_amount") or row.get("base_amount")))
                fill = FillReport(VenueId.LIGHTER, str(row.get("trade_id") or cid_s), cid_s, qty,
                                  Decimal(str(row["price"])), Decimal(str(row.get("fee") or 0)),
                                  "maker" if row.get("is_maker") else "taker", ts)
                evs.append(ExchangeEvent(EventKind.FILL, VenueId.LIGHTER, cid_s, ts, fill=fill))
                continue
            except Exception:  # noqa: BLE001
                pass
        st = str(row.get("status") or "").lower()
        kind = {"filled": EventKind.FILL, "canceled": EventKind.CANCELED, "cancelled": EventKind.CANCELED,
                "rejected": EventKind.REJECT, "expired": EventKind.EXPIRED, "open": EventKind.ACK,
                "acked": EventKind.ACK}.get(st)
        if kind is not None:
            evs.append(ExchangeEvent(kind, VenueId.LIGHTER, cid_s, ts, reason=st))
    return evs


__all__ = ["TESTNET_CHAIN_ID", "TESTNET_REST", "TESTNET_WS", "TX_L2_CANCEL_ALL_ORDERS", "TX_L2_CANCEL_ORDER",
           "TX_L2_CREATE_ORDER", "LighterExecution", "LighterSigner", "OfficialLighterSigner",
           "OfficialSignerNotAvailable", "RecordingSigner"]
