"""Hyperliquid Testnet execution adapter (Sprint 5B). EIP-712 agent-wallet L1 signing (eth-account + msgpack).

Hosts (official SDK / gitbook, verified 2026-12-02): REST ``https://api.hyperliquid-testnet.xyz``,
WS ``wss://api.hyperliquid-testnet.xyz/ws``. The adapter class stays on that testnet guard.
A signed Entropy mainnet request is a separate function and is refused unless the guard is mainnet
and the URL passes ``check_entropy_pilot_exchange``.

L1 actions are signed as recommended by official signing.md: msgpack the action (field order matters),
append the nonce, hash, then EIP-712 ``Agent`` with domain Exchange / version 1 / chainId 1337 /
zero verifying contract. Testnet phantom-agent source is ``"b"`` (mainnet would be ``"a"`` — never used
here; EnvironmentGuard refuses mainnet). Price/size strings go through the Sprint 4A 5-significant-figure
formatter (:mod:`trader_core.hl_format`).

``dry_run=True`` signs locally and never opens a socket.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Mapping

import msgpack
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

from trader_core.clock import Clock
from trader_core.dec import ZERO, loads as dec_loads
from trader_core.exec_base import (MAINNET_ENV, MAINNET_PUBLIC_MARKET_DATA_HOSTS,
                                   BusinessRejectError, DeadManAck, EnvironmentGuard, EnvironmentViolation,
                                   ExecutionError, QueryResult, VenueBalance, VenuePosition, make_error)
from trader_core.hl_format import conservative_price_rounding, format_price, format_size, to_wire
from trader_core.models import Side, VenueId
from trader_core.oms import EventKind, ExchangeEvent, FillReport, OrderSnapshot, OrderStatus, TimeInForce, VenueOrderState

TESTNET_REST = "https://api.hyperliquid-testnet.xyz"
TESTNET_WS = "wss://api.hyperliquid-testnet.xyz/ws"
REQUEST_TIMEOUT_S = 10
TIF_WIRE = {TimeInForce.GTT: "Gtc", TimeInForce.IOC: "Ioc", TimeInForce.POST_ONLY: "Alo"}
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


def action_hash(action: Mapping[str, Any], nonce: int, vault_address: str | None = None,
                expires_after: int | None = None) -> bytes:
    """Official L1 action hash: msgpack(action) + nonce (8-byte big-endian) + vault flag + optional expiresAfter."""
    data = msgpack.packb(action, use_bin_type=True)
    data += int(nonce).to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01" + bytes.fromhex(vault_address.lower().removeprefix("0x"))
    if expires_after is not None:
        data += b"\x00" + int(expires_after).to_bytes(8, "big")
    return keccak(data)


def sign_l1_action(secret_hex: str, action: Mapping[str, Any], nonce: int, *,
                   is_mainnet: bool = False, vault_address: str | None = None,
                   expires_after: int | None = None) -> dict[str, Any]:
    """EIP-712 L1 signature. ``is_mainnet`` must be False on this adapter (testnet source ``b``)."""
    if is_mainnet:
        raise BusinessRejectError(VenueId.HYPERLIQUID, "mainnet L1 signing is refused")
    digest = action_hash(action, nonce, vault_address, expires_after)
    typed = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Agent": [
                {"name": "source", "type": "string"},
                {"name": "connectionId", "type": "bytes32"},
            ],
        },
        "primaryType": "Agent",
        "domain": {"name": "Exchange", "version": "1", "chainId": 1337, "verifyingContract": ZERO_ADDRESS},
        "message": {"source": "b", "connectionId": digest},
    }
    encoded = encode_typed_data(full_message=typed)
    signed = Account.from_key(secret_hex).sign_message(encoded)
    # eth_utils.to_hex(int) strips leading zero nibbles; EIP-712 r/s are 32-byte words.
    return {"r": "0x" + int(signed.r).to_bytes(32, "big").hex(),
            "s": "0x" + int(signed.s).to_bytes(32, "big").hex(),
            "v": int(signed.v)}


def sign_entropy_mainnet_l1(secret_hex: str, action: Mapping[str, Any], nonce: int) -> dict[str, Any]:
    """EIP-712 L1 signature for Entropy mainnet (source ``a``). No socket and no host choice.

    :func:`sign_l1_action` stays the testnet signer and still refuses ``is_mainnet=True``.
    """
    if not isinstance(secret_hex, str) or not secret_hex.strip():
        raise BusinessRejectError(VenueId.HYPERLIQUID, "entropy secret is missing")
    if not isinstance(nonce, int) or isinstance(nonce, bool):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "nonce is not an int")
    secret = secret_hex if secret_hex.startswith("0x") else "0x" + secret_hex
    digest = action_hash(action, nonce)
    typed = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Agent": [
                {"name": "source", "type": "string"},
                {"name": "connectionId", "type": "bytes32"},
            ],
        },
        "primaryType": "Agent",
        "domain": {"name": "Exchange", "version": "1", "chainId": 1337, "verifyingContract": ZERO_ADDRESS},
        "message": {"source": "a", "connectionId": digest},
    }
    try:
        encoded = encode_typed_data(full_message=typed)
        signed = Account.from_key(secret).sign_message(encoded)
    except Exception:
        raise BusinessRejectError(VenueId.HYPERLIQUID, "entropy secret rejected") from None
    return {"r": "0x" + int(signed.r).to_bytes(32, "big").hex(),
            "s": "0x" + int(signed.s).to_bytes(32, "big").hex(),
            "v": int(signed.v)}


def post_entropy_mainnet(guard: EnvironmentGuard, secret_hex: str, action: Mapping[str, Any], nonce: int, *,
                         timeout_s: int = REQUEST_TIMEOUT_S, opener: Any = None) -> Any:
    """POST one signed Entropy mainnet request. A testnet guard never reaches the socket."""
    if not guard.is_mainnet:
        raise EnvironmentViolation("entropy mainnet post requires mainnet mode")
    target = "https://" + _PUBLIC_INFO_HOST + "/exchange"
    guard.check_entropy_pilot_exchange(target)
    signature = sign_entropy_mainnet_l1(secret_hex, action, nonce)
    payload = {"action": dict(action), "nonce": nonce, "signature": signature}
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    send = urlopen if opener is None else opener
    req = Request(
        target, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"User-Agent": "trader-core-entropy-pilot", "Content-Type": "application/json"})
    try:
        with send(req, timeout=timeout_s) as resp:  # noqa: S310 — pilot exchange host already checked
            raw = resp.read()
    except HTTPError as exc:
        raise BusinessRejectError(VenueId.HYPERLIQUID, f"exchange http {exc.code}") from None
    data = dec_loads(raw) if raw else {}
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise BusinessRejectError(VenueId.HYPERLIQUID, "exchange rejected the request")
    return data


class HyperliquidExecution:
    venue = VenueId.HYPERLIQUID
    environment = "testnet"

    def __init__(self, guard: EnvironmentGuard, clock: Clock, *, secret_hex: str, account_address: str,
                 asset_index: Mapping[str, int] | None = None, rest_url: str = TESTNET_REST,
                 ws_url: str = TESTNET_WS, dry_run: bool = False,
                 request_timeout_s: int = REQUEST_TIMEOUT_S, sz_decimals: Mapping[str, int] | None = None) -> None:
        guard.check_endpoint(self.venue, rest_url)
        guard.check_endpoint(self.venue, ws_url)
        self.guard, self.clock = guard, clock
        self.rest_url, self.ws_url = rest_url.rstrip("/"), ws_url
        self.dry_run = dry_run
        self.request_timeout_s = request_timeout_s
        self.account = account_address.lower()
        self._sk = secret_hex if secret_hex.startswith("0x") else "0x" + secret_hex
        # recover the agent address for tests (never logged)
        self.agent_address = Account.from_key(self._sk).address.lower()
        self.asset_index = dict(asset_index or {})
        self.sz_decimals = dict(sz_decimals or {})
        self._session: Any = None
        self._events: list[ExchangeEvent] = []
        self.signed: list[dict[str, Any]] = []

    def __repr__(self) -> str:
        return f"HyperliquidExecution(dry_run={self.dry_run}, rest={self.rest_url!r})"

    def _asset(self, order: OrderSnapshot) -> int:
        key = order.request.native_symbol or order.request.canonical_symbol
        if key not in self.asset_index:
            raise BusinessRejectError(self.venue, f"no Hyperliquid asset index for {key} (pass asset_index)")
        return self.asset_index[key]

    def _szd(self, order: OrderSnapshot) -> int:
        key = order.request.native_symbol or order.request.canonical_symbol
        return int(self.sz_decimals.get(key, 0))

    def order_action(self, order: OrderSnapshot) -> dict[str, Any]:
        if order.request.tif is TimeInForce.FOK:
            raise BusinessRejectError(self.venue, "Hyperliquid has no FOK time-in-force")
        tif = TIF_WIRE[order.request.tif]
        szd = self._szd(order)
        px = to_wire(format_price(order.request.price, szd,
                                 rounding=conservative_price_rounding(order.request.side is Side.BUY)))
        sz = to_wire(format_size(order.request.qty, szd))
        wire_order: dict[str, Any] = {
            "a": self._asset(order),
            "b": order.request.side is Side.BUY,
            "p": px,
            "s": sz,
            "r": bool(order.request.reduce_only),
            "t": {"limit": {"tif": tif}},
            "c": order.client_order_id if order.client_order_id.startswith("0x") else None,
        }
        if wire_order["c"] is None:
            wire_order.pop("c")
        return {"type": "order", "orders": [wire_order], "grouping": "na"}

    def cancel_action(self, order: OrderSnapshot) -> dict[str, Any]:
        return {"type": "cancelByCloid",
                "cancels": [{"asset": self._asset(order), "cloid": order.client_order_id}]}

    def schedule_cancel_action(self, deadline_ms: int | None) -> dict[str, Any]:
        action: dict[str, Any] = {"type": "scheduleCancel"}
        if deadline_ms is not None:
            action["time"] = int(deadline_ms)
        return action

    def sign_action(self, action: Mapping[str, Any], nonce: int | None = None) -> dict[str, Any]:
        n = self.clock.now_ms() if nonce is None else nonce
        sig = sign_l1_action(self._sk, action, n, is_mainnet=False)
        envelope = {"action": dict(action), "nonce": n, "signature": sig}
        self.signed.append({"action": dict(action), "nonce": n, "recovered": self.agent_address})
        return envelope

    async def _post(self, path: str, body: Mapping[str, Any]) -> Any:
        if self.dry_run:
            raise RuntimeError("dry-run: Hyperliquid network disabled")
        url = self.rest_url + path
        self.guard.check_endpoint(self.venue, self.rest_url)
        try:
            import aiohttp
            if self._session is None:
                self._session = aiohttp.ClientSession()
            async with self._session.post(url, json=dict(body),
                                          timeout=aiohttp.ClientTimeout(total=self.request_timeout_s)) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise make_error(self.venue, text[:300], http_status=resp.status)
                try:
                    return json.loads(text) if text else {}
                except json.JSONDecodeError:
                    return {"raw": text}
        except ExecutionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise make_error(self.venue, f"{type(exc).__name__}: {exc}", exc=exc) from exc

    async def submit_order(self, order: OrderSnapshot) -> None:
        env = self.sign_action(self.order_action(order))
        if self.dry_run:
            return
        await self._post("/exchange", env)

    async def cancel_order(self, order: OrderSnapshot) -> None:
        env = self.sign_action(self.cancel_action(order))
        if self.dry_run:
            return
        await self._post("/exchange", env)

    async def query_order(self, client_order_id: str) -> QueryResult:
        if self.dry_run:
            return QueryResult(found=None)
        data = await self._post("/info", {"type": "orderStatus", "user": self.account, "oid": client_order_id})
        parsed = _parse_hl_order_status(data)
        if parsed is None:
            return QueryResult(found=None)
        status, order = parsed
        mapped = _HL_STATUS.get(status.lower(), OrderStatus.ACKED)
        filled = ZERO
        try:
            orig = Decimal(str(order["origSz"])) if "origSz" in order else None
            rest = Decimal(str(order["sz"])) if "sz" in order else ZERO
            filled = (orig - rest) if orig is not None else ZERO
        except Exception:  # noqa: BLE001
            filled = ZERO
        return QueryResult(found=VenueOrderState(
            client_order_id, mapped, filled, (), exchange_order_id=str(order.get("oid") or "")))

    async def poll_events(self, now_ms: int) -> list[ExchangeEvent]:
        ev, self._events = self._events, []
        return ev

    def ingest_ws_frame(self, frame: Mapping[str, Any]) -> list[ExchangeEvent]:
        evs = _parse_hl_ws(frame, self.account)
        self._events.extend(evs)
        return evs

    async def query_positions(self) -> tuple[VenuePosition, ...]:
        if self.dry_run:
            return ()
        data = await self._post("/info", {"type": "clearinghouseState", "user": self.account})
        out: list[VenuePosition] = []
        aps = data.get("assetPositions") if isinstance(data, dict) else None
        if isinstance(aps, list):
            for item in aps:
                pos = item.get("position") if isinstance(item, dict) else None
                if not isinstance(pos, dict) or "szi" not in pos:
                    continue
                coin = str(pos.get("coin", ""))
                entry = pos.get("entryPx")
                out.append(VenuePosition(self.venue, coin, Decimal(str(pos["szi"])),
                                         Decimal(str(entry)) if entry not in (None, "") else None))
        return tuple(out)

    async def query_balances(self) -> tuple[VenueBalance, ...]:
        if self.dry_run:
            return ()
        data = await self._post("/info", {"type": "clearinghouseState", "user": self.account})
        if not isinstance(data, dict):
            return ()
        ms = data.get("marginSummary") or {}
        acc = data.get("withdrawable") or (ms.get("accountValue") if isinstance(ms, dict) else None)
        if acc is None and isinstance(ms, dict):
            acc = ms.get("accountValue")
        if acc is None:
            return ()
        total = Decimal(str(ms.get("accountValue", acc) if isinstance(ms, dict) else acc))
        avail = Decimal(str(data["withdrawable"])) if "withdrawable" in data else total
        return (VenueBalance(self.venue, "USDC", total, avail),)

    async def set_dead_man_switch(self, deadline_ms: int | None) -> DeadManAck:
        env = self.sign_action(self.schedule_cancel_action(deadline_ms))
        if self.dry_run:
            return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())
        await self._post("/exchange", env)
        return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


def _parse_hl_ws(frame: Mapping[str, Any], account: str) -> list[ExchangeEvent]:
    evs: list[ExchangeEvent] = []
    channel = str(frame.get("channel") or frame.get("type") or "")
    data = frame.get("data") or frame
    items: list[Any]
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and "fills" in data and isinstance(data["fills"], list):
        items = data["fills"]
        channel = "userEvents"
    elif isinstance(data, dict) and "statuses" in data:
        items = data["statuses"] if isinstance(data["statuses"], list) else [data]
    else:
        items = [data]
    for row in items:
        if not isinstance(row, dict):
            continue
        cid = row.get("cloid") or row.get("c") or (row.get("order") or {}).get("cloid") if isinstance(row.get("order"), dict) else row.get("cloid")
        if not cid:
            continue
        cid = str(cid)
        ts = int(row.get("time") or row.get("t") or 0)
        if "px" in row and "sz" in row and ("userEvents" in channel or "fill" in channel.lower() or "closedPnl" in row):
            try:
                fill = FillReport(VenueId.HYPERLIQUID, str(row.get("tid") or row.get("hash") or cid), cid,
                                  Decimal(str(row["sz"])), Decimal(str(row["px"])),
                                  Decimal(str(row.get("fee") or 0)),
                                  "maker" if str(row.get("dir") or row.get("crossed") or "") == "False"
                                  or row.get("crossed") is False else "taker", ts)
                evs.append(ExchangeEvent(EventKind.FILL, VenueId.HYPERLIQUID, cid, ts, fill=fill,
                                         exchange_order_id=str(row.get("oid") or "")))
                continue
            except Exception:  # noqa: BLE001
                pass
        st = str(row.get("status") or "").lower()
        kind = {"open": EventKind.ACK, "filled": EventKind.FILL, "canceled": EventKind.CANCELED,
                "cancelled": EventKind.CANCELED, "rejected": EventKind.REJECT}.get(st)
        if kind is not None:
            evs.append(ExchangeEvent(kind, VenueId.HYPERLIQUID, cid, ts,
                                     exchange_order_id=str(row.get("oid") or ""), reason=st))
    return evs



def fetch_all_mids(guard: EnvironmentGuard, rest_url: str = TESTNET_REST, *, timeout_s: int = 10) -> dict[str, Decimal]:
    """Unauthenticated POST ``{"type": "allMids"}`` to official HL testnet ``/info``."""
    from urllib.request import Request, urlopen
    guard.check_endpoint(VenueId.HYPERLIQUID, rest_url)
    target = rest_url.rstrip("/") + "/info"
    payload = json.dumps({"type": "allMids"}).encode("utf-8")
    req = Request(target, data=payload, method="POST",
                  headers={"User-Agent": "trader-core-testnet-smoke", "Content-Type": "application/json"})
    with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — host already EnvironmentGuard-checked
        raw = resp.read()
    data = dec_loads(raw) if raw else {}
    if not isinstance(data, dict):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "allMids did not return an object")
    out: dict[str, Decimal] = {}
    for k, v in data.items():
        if v in (None, ""):
            continue
        out[str(k)] = Decimal(str(v))
    return out


def fetch_user_role(guard: EnvironmentGuard, user: str, rest_url: str = TESTNET_REST, *,
                    timeout_s: int = 10) -> dict[str, Any]:
    """Unauthenticated POST ``{"type": "userRole"}`` on the guarded testnet ``/info`` host."""
    from urllib.request import Request, urlopen
    guard.check_endpoint(VenueId.HYPERLIQUID, rest_url)
    target = rest_url.rstrip("/") + "/info"
    payload = json.dumps({"type": "userRole", "user": user}).encode("utf-8")
    req = Request(target, data=payload, method="POST",
                  headers={"User-Agent": "trader-core-testnet-smoke", "Content-Type": "application/json"})
    with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — host already EnvironmentGuard-checked
        raw = resp.read()
    data = dec_loads(raw) if raw else {}
    if not isinstance(data, dict):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "userRole did not return an object")
    return data


_HL_STATUS = {
    "open": OrderStatus.ACKED,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELED,
    "cancelled": OrderStatus.CANCELED,
    "margincanceled": OrderStatus.CANCELED,
    "rejected": OrderStatus.REJECTED,
    "triggered": OrderStatus.ACKED,
}


def _parse_hl_order_status(data: Any) -> tuple[str, Mapping[str, Any]] | None:
    """Map official ``orderStatus``. ``unknownOid`` is absent. Sizes live under ``order.order``."""
    if not isinstance(data, dict):
        return None
    top = str(data.get("status") or "").lower()
    if top in ("", "unknown", "unknownoid", "error") or top.startswith("unknown"):
        return None
    wrapper = data.get("order")
    if not isinstance(wrapper, dict):
        return None
    inner = wrapper.get("order")
    order = inner if isinstance(inner, dict) else wrapper
    status = str(wrapper.get("status") or top)
    if not status or status.lower().startswith("unknown"):
        return None
    return status, order


def fetch_perp_meta(guard: EnvironmentGuard, rest_url: str = TESTNET_REST, *,
                    timeout_s: int = 10) -> tuple[dict[str, int], dict[str, int]]:
    """Unauthenticated POST ``{"type": "meta"}`` on the guarded testnet ``/info`` host.

    Returns ``(asset_index, sz_decimals)`` from ``universe`` list order. Nothing is hardcoded.
    """
    from urllib.request import Request, urlopen
    guard.check_endpoint(VenueId.HYPERLIQUID, rest_url)
    target = rest_url.rstrip("/") + "/info"
    payload = json.dumps({"type": "meta"}).encode("utf-8")
    req = Request(target, data=payload, method="POST",
                  headers={"User-Agent": "trader-core-testnet-smoke", "Content-Type": "application/json"})
    with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — host already EnvironmentGuard-checked
        raw = resp.read()
    data = dec_loads(raw) if raw else {}
    meta = data.get("universe") if isinstance(data, dict) else None
    if not isinstance(meta, list):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "meta did not return universe")
    index: dict[str, int] = {}
    decimals: dict[str, int] = {}
    for i, row in enumerate(meta):
        if not isinstance(row, dict) or "name" not in row:
            continue
        name = str(row["name"])
        index[name] = i
        if "szDecimals" in row:
            decimals[name] = int(row["szDecimals"])
    return index, decimals


_READ_INFO_TYPES = frozenset({"clearinghouseState", "portfolio"})


def fetch_info_read(guard: EnvironmentGuard, info_type: str, user: str, rest_url: str = TESTNET_REST, *,
                    dex: str | None = None, timeout_s: int = 10) -> Any:
    """Unauthenticated POST of a read-only ``/info`` account query. Testnet host only.

    ``clearinghouseState`` and ``portfolio`` are the only accepted types. ``dex``, when set,
    may only be the HIP-3 book ``io``. This function does not sign and does not trade.
    """
    from urllib.request import Request, urlopen
    if info_type not in _READ_INFO_TYPES:
        raise BusinessRejectError(VenueId.HYPERLIQUID, "info type is not a read-only account query")
    if dex not in (None, "io"):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "dex is not the read-only HIP-3 book")
    if not str(user or "").strip():
        raise BusinessRejectError(VenueId.HYPERLIQUID, "user is required")
    guard.check_endpoint(VenueId.HYPERLIQUID, rest_url)
    target = rest_url.rstrip("/") + "/info"
    payload_obj: dict[str, str] = {"type": info_type, "user": user}
    if dex is not None:
        payload_obj["dex"] = dex
    payload = json.dumps(payload_obj).encode("utf-8")
    req = Request(target, data=payload, method="POST",
                  headers={"User-Agent": "trader-core-testnet-smoke", "Content-Type": "application/json"})
    with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — host already EnvironmentGuard-checked
        raw = resp.read()
    data = dec_loads(raw) if raw else None
    if info_type == "portfolio":
        if not isinstance(data, list):
            raise BusinessRejectError(VenueId.HYPERLIQUID, "portfolio did not return a list")
        return data
    if not isinstance(data, dict):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "clearinghouseState did not return an object")
    return data


_PUBLIC_INFO_HOST = "api.hyperliquid.xyz"
_PUBLIC_INFO_TYPES = frozenset({"allMids", "clearinghouseState", "portfolio"})


def _public_address(value: str) -> str:
    text = str(value or "").strip().lower()
    if len(text) == 42 and text.startswith("0x") and all(ch in "0123456789abcdef" for ch in text[2:]):
        return text
    return ""


def fetch_public_mainnet_info(info_type: str, *, user: str = "", dex: str | None = None,
                              timeout_s: int = 10) -> Any:
    """Unsigned POST to the public Hyperliquid mainnet ``/info`` host.

    Accepted queries are ``allMids`` for the ``io`` book, ``clearinghouseState`` with
    ``dex="io"``, and ``portfolio`` for the supplied public address. The URL is not a
    parameter. This function does not read credentials and does not trade.
    """
    from urllib.request import Request, urlopen
    if info_type not in _PUBLIC_INFO_TYPES:
        raise BusinessRejectError(VenueId.HYPERLIQUID, "info type is not a public read")
    payload: dict[str, str] = {"type": info_type}
    if info_type == "allMids":
        if user or dex not in (None, "io"):
            raise BusinessRejectError(VenueId.HYPERLIQUID, "allMids public read takes no account")
        payload["dex"] = "io"
    elif info_type == "clearinghouseState":
        if dex != "io" or not _public_address(user):
            raise BusinessRejectError(VenueId.HYPERLIQUID, "clearinghouseState public read is dex io only")
        payload["user"] = _public_address(user)
        payload["dex"] = "io"
    else:
        if dex is not None or not _public_address(user):
            raise BusinessRejectError(VenueId.HYPERLIQUID, "portfolio public read needs a public address")
        payload["user"] = _public_address(user)
    if _PUBLIC_INFO_HOST not in MAINNET_PUBLIC_MARKET_DATA_HOSTS:
        raise BusinessRejectError(VenueId.HYPERLIQUID, "public info host is not an allowed market-data host")
    target = "https://" + _PUBLIC_INFO_HOST + "/info"
    guard = EnvironmentGuard(MAINNET_ENV)
    guard.check_market_data_endpoint(target)
    req = Request(target, data=json.dumps(payload).encode("utf-8"), method="POST",
                  headers={"User-Agent": "trader-core-public-info", "Content-Type": "application/json"})
    with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — market-data host already checked
        raw = resp.read()
    data = dec_loads(raw) if raw else None
    if info_type == "portfolio":
        if not isinstance(data, list):
            raise BusinessRejectError(VenueId.HYPERLIQUID, "portfolio did not return a list")
        return data
    if not isinstance(data, dict):
        raise BusinessRejectError(VenueId.HYPERLIQUID, "public info did not return an object")
    return data


__all__ = ["TESTNET_REST", "TESTNET_WS", "HyperliquidExecution", "action_hash", "fetch_all_mids",
           "fetch_info_read", "fetch_perp_meta", "fetch_public_mainnet_info", "fetch_user_role",
           "post_entropy_mainnet", "sign_entropy_mainnet_l1", "sign_l1_action"]
