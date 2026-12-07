"""Lighter Testnet execution adapter (Sprint 5B + 5C RH testnet). Official signing is injected, never bundled.

Default deployment is official **Lighter RH Testnet** (docs.lighter.xyz, verified 2026-12-02): REST
``https://api.rh-testnet.lighter.xyz``, WS ``wss://api.rh-testnet.lighter.xyz/stream``, chain ID **300**.
The classic testnet profile (``api.testnet.lighter.xyz``, also chain 300) is still documented and remains
selectable only as a bound :class:`~trader_core.exec_base.DeploymentProfile`. Mainnet hosts (including
``api.rh.lighter.xyz`` / ``wss://api.rh.lighter.xyz/stream``) and chain 304 / 466324 are hard-denied.
API key indexes must be 4-156 or 158-254 (reserved 0-3, 157, 255).

The official Python SDK "uses a binary for the signer; the code is in the lighter-go public repo" and "the
same signer ships as a C shared library (``shared-object`` / ``.dylib`` / ``.dll``)". That is **not** a well-known
pure-Python library. This module therefore talks only to an injectable :class:`LighterSigner` protocol.

* We do **not** ship, download, or ``C-types``-load a ``shared-object``. The static guard's no-``shared-object`` / no-C-types /
  no-C-FFI rule stays in force.
* :class:`OfficialLighterSigner` is a documented stub that raises :class:`OfficialSignerNotAvailable`
  explaining the license / security boundary. The operator may later inject a signer they have reviewed.
* Tests and ``--dry-run-sign`` use a fake signer (or report that no official signer is injected).
* ``client_order_index`` comes from the OMS persisted cursors (``1 <= index <= 2**48-1``).
* Live nonces are allocated per API-key slot by :meth:`LighterExecution._allocate_nonce`
  from official ``GET /api/v1/nextNonce`` (response field ``nonce``). The venue nonce is
  the source of truth; an OMS-persisted ``order.nonce`` / ``cancel_nonce`` is used only
  when it equals the venue next nonce, otherwise it is overwritten so OMS can reconcile.
  ``--dry-run-sign`` uses per-slot local counters and never fetches.
* Scheduled cancel-all uses official ``NilMarketIndex`` 255 (all markets; not a real market id such as RH 4096).
  Dual-slot mode uses a **separate, non-whitelisted** DMS index (official 71003). Single-key mode
  (``dms_key_index == api_key_index``) is allowed: trade and DMS share one lock and one nonce cache.
  The operator must then use a **non-whitelisted** key, or 71003 will still reject TxType 16.

``dry_run=True`` builds the unsigned payload and calls the injected signer locally; it never opens a socket.
"""
from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import replace
from decimal import Decimal
from http.client import HTTPConnection
from typing import Any, Mapping, Protocol, runtime_checkable
from urllib.parse import urlparse

from trader_core.clock import Clock
from trader_core.dec import ZERO, loads as dec_loads
from trader_core.exec_base import (DEFAULT_LIGHTER_MAINNET_PROFILE, DEFAULT_LIGHTER_PROFILE, MAINNET_ENV,
                                   BusinessRejectError, DeadManAck, DeploymentProfile,
                                   EnvironmentGuard, EnvironmentViolation, ExecutionError, QueryResult,
                                   RetryableNetworkError, VenueBalance, VenuePosition, make_error,
                                   validate_lighter_api_key_index)
from trader_core.lighter_rest import (find_order, parse_balances, parse_next_nonce, parse_positions)
from trader_core.models import Side, VenueId
from trader_core.oms import (EventKind, ExchangeEvent, FillReport, LIGHTER_MAX_NONCE,
                             LIGHTER_MAX_ORDER_EXPIRY_PERIOD_MS, LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS,
                             LIGHTER_NIL_ORDER_EXPIRY, OrderSnapshot, TimeInForce, VenueOrderState)
from trader_core.registry import InstrumentRegistry

TESTNET_REST = DEFAULT_LIGHTER_PROFILE.rest_url
TESTNET_WS = DEFAULT_LIGHTER_PROFILE.ws_url
TESTNET_CHAIN_ID = 300
MAINNET_CHAIN_ID = 304                     # Sprint 6B: EnvironmentGuard("mainnet") only (LIGHTER_MAINNET profile)
AUTH_TOKEN_TTL_S = 3600  # official max is 8 hours; we mint 1 hour
INACTIVE_ORDERS_LIMIT = 100  # official maximum for accountInactiveOrders
REQUEST_TIMEOUT_S = 10
# Official lighter-go constants.go (copied into docs_snapshot/lighter_go_constants_cancel_all_20261202.go)
TX_L2_CREATE_ORDER = 14
TX_L2_CANCEL_ORDER = 15
TX_L2_CANCEL_ALL_ORDERS = 16
# Official lighter-go NilMarketIndex (int64): all-markets sentinel. 255 is never a real
# market id; RH BTC market_id 4096 is a regular market. Scheduled cancel-all must use 255.
LIGHTER_CANCEL_ALL_MARKET_INDEX = 255
# Official accountActiveOrders / accountInactiveOrders default market_id (int16 255) =
# "all markets" (same numeric value as NilMarketIndex; not a real RH market such as BTC 4096).
LIGHTER_ALL_MARKETS_MARKET_ID = 255
# Official nonce-class sendTx codes (data-structures-constants-and-errors.md). 20001 is
# AppErrInvalidParam (not a nonce error).
LIGHTER_NONCE_ERROR_CODES = frozenset({21101, 21104, 21105})


def _as_int_code(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None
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

    def create_auth_token(self, *, deadline_unix: int, api_key_index: int, account_index: int) -> str: ...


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

    def create_auth_token(self, **kwargs: Any) -> str:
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

    def create_auth_token(self, **kwargs: Any) -> str:
        return self._rec("create_auth_token", kwargs)



def assert_loopback_signer_target(url: str) -> str:
    """Refuse any signer URL that is not ``http://127.0.0.1[:port][/path]`` or a ``unix://`` socket path."""
    if not isinstance(url, str) or not url:
        raise EnvironmentViolation("signer target must be a non-empty string")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in url) or "\\" in url or not url.isascii():
        raise EnvironmentViolation(f"malformed signer target: {url!r}")
    if url.startswith("unix://"):
        path = url[len("unix://"):]
        if not path.startswith("/") or ".." in path.split("/"):
            raise EnvironmentViolation(f"unix signer socket must be an absolute path, got {url!r}")
        return url
    parsed = urlparse(url)
    if parsed.scheme != "http":
        raise EnvironmentViolation("LocalHttpLighterSigner allows only http://127.0.0.1 or unix://")
    host = (parsed.hostname or "").lower()
    if host != "127.0.0.1":
        raise EnvironmentViolation(f"signer target host {host!r} is not 127.0.0.1")
    if parsed.port is not None and not 0 < parsed.port < 65536:
        raise EnvironmentViolation(f"bad signer port in {url!r}")
    if parsed.username or parsed.password:
        raise EnvironmentViolation("userinfo in signer target refused")
    return url


class _UnixHTTPConnection(HTTPConnection):
    def __init__(self, socket_path: str, timeout: int) -> None:
        super().__init__("127.0.0.1", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class LocalHttpLighterSigner:
    """Python client for ``tools/lighter_signer_go``. Targets 127.0.0.1 or a unix socket only.

    Does not load a C shared library. The static guard's no-shared-object / no-C-types rule is unchanged.
    """

    def __init__(self, base_url: str, *, timeout_s: int = 5) -> None:
        self.base_url = assert_loopback_signer_target(base_url).rstrip("/")
        self.timeout_s = timeout_s

    def health(self) -> dict[str, Any]:
        """``GET /health`` of the local signer: ``ok``, ``chainId``, ``singleKeyMode``, key indexes, ``env``."""
        return self._post("/health", None)

    def _post(self, path: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        assert_loopback_signer_target(self.base_url if self.base_url.startswith("unix://") else self.base_url)
        method = "GET" if payload is None else "POST"
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers = {} if payload is None else {"Content-Type": "application/json", "Content-Length": str(len(body))}
        if self.base_url.startswith("unix://"):
            conn: HTTPConnection = _UnixHTTPConnection(self.base_url[len("unix://"):], self.timeout_s)
            request_path = path
        else:
            parsed = urlparse(self.base_url)
            conn = HTTPConnection("127.0.0.1", parsed.port or 80, timeout=self.timeout_s)
            prefix = parsed.path.rstrip("/")
            request_path = prefix + path
        try:
            conn.request(method, request_path, body=body or None, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()
        if resp.status >= 400:
            raise OfficialSignerNotAvailable(f"local signer HTTP {resp.status}: {raw[:200]!r}")
        data = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise OfficialSignerNotAvailable("local signer returned a non-object")
        if data.get("error"):
            raise OfficialSignerNotAvailable(str(data["error"]))
        return data

    def sign_create_order(self, **kwargs: Any) -> str:
        data = self._post("/v1/sign/create-order", kwargs)
        return str(data["txInfo"])

    def sign_cancel_order(self, **kwargs: Any) -> str:
        data = self._post("/v1/sign/cancel-order", kwargs)
        return str(data["txInfo"])

    def sign_cancel_all_orders(self, **kwargs: Any) -> str:
        data = self._post("/v1/sign/cancel-all", kwargs)
        return str(data["txInfo"])

    def create_auth_token(self, **kwargs: Any) -> str:
        data = self._post("/v1/auth-token", kwargs)
        return str(data["authToken"])


def check_mainnet_signer_health(health: Any, *, trade_key_index: int | None = None,
                                dms_key_index: int | None = None) -> None:
    """Sprint 6B pure check of the Go signer ``/health`` body for mainnet use (see tools/lighter_signer_go)."""
    if not isinstance(health, Mapping):
        raise EnvironmentViolation("signer /health is not an object")
    chain = health.get("chainId")
    if not isinstance(chain, int) or isinstance(chain, bool) or chain != MAINNET_CHAIN_ID:
        raise EnvironmentViolation(f"signer /health chainId={chain!r}, mainnet needs {MAINNET_CHAIN_ID}")
    if health.get("singleKeyMode") is not False:
        raise EnvironmentViolation(f"signer /health singleKeyMode={health.get('singleKeyMode')!r}; mainnet needs false")
    if health.get("env") != MAINNET_ENV:
        raise EnvironmentViolation(f"signer /health env={health.get('env')!r}; mainnet needs 'mainnet'")
    t_idx, d_idx = health.get("tradeKeyIndex"), health.get("dmsKeyIndex")
    if t_idx == d_idx:
        raise EnvironmentViolation("signer /health reports equal trade and DMS key indexes")
    if trade_key_index is not None and t_idx != trade_key_index:
        raise EnvironmentViolation(f"signer tradeKeyIndex {t_idx!r} != adapter api_key_index {trade_key_index}")
    if dms_key_index is not None and d_idx != dms_key_index:
        raise EnvironmentViolation(f"signer dmsKeyIndex {d_idx!r} != adapter dms_key_index {dms_key_index}")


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
                 dms_key_index: int, profile: DeploymentProfile | str | None = None,
                 rest_url: str | None = None, ws_url: str | None = None,
                 chain_id: int | None = None, dry_run: bool = False,
                 request_timeout_s: int = REQUEST_TIMEOUT_S) -> None:
        mainnet = getattr(guard, "env", None) == MAINNET_ENV
        if profile is None:
            bound = DEFAULT_LIGHTER_MAINNET_PROFILE if mainnet else DEFAULT_LIGHTER_PROFILE
        elif isinstance(profile, str):
            from trader_core.exec_base import DEPLOYMENT_PROFILES_BY_NAME
            try:
                bound = DEPLOYMENT_PROFILES_BY_NAME[profile]
            except KeyError as exc:
                raise EnvironmentViolation(f"unknown Lighter deployment profile {profile!r}") from exc
        else:
            bound = profile
        if bound.venue is not self.venue:
            raise EnvironmentViolation(f"profile {bound.name} is not a Lighter profile")
        rest_url = rest_url if rest_url is not None else bound.rest_url
        ws_url = ws_url if ws_url is not None else bound.ws_url
        if chain_id is None:
            chain_id = MAINNET_CHAIN_ID if mainnet else TESTNET_CHAIN_ID
        guard.check_bound_endpoints(self.venue, rest_url, ws_url, chain_id)
        validate_lighter_api_key_index(api_key_index, name="api_key_index")
        validate_lighter_api_key_index(dms_key_index, name="dms_key_index")
        if mainnet and api_key_index == dms_key_index:
            # Sprint 6B: mainnet forbids single-key mode — the DMS key must be physically separate.
            raise EnvironmentViolation("mainnet Lighter refuses single-key mode: api_key_index == dms_key_index "
                                       f"({api_key_index}); use separate trade and DMS keys")
        self.environment = MAINNET_ENV if mainnet else "testnet"
        self._signer_health_ok = not mainnet
        # Equal indexes are single-key mode: one non-whitelisted key signs both orders and
        # cancel-all (official 71003 is then an operator precondition, not a constructor check).
        self.guard, self.clock, self.registry = guard, clock, registry
        self.signer = signer
        self.account_index = account_index
        self.api_key_index = api_key_index
        self.dms_key_index = dms_key_index
        self.single_key_mode = dms_key_index == api_key_index
        self.profile = bound
        self.rest_url, self.ws_url, self.chain_id = rest_url.rstrip("/"), ws_url, chain_id
        self.dry_run = dry_run
        self.request_timeout_s = request_timeout_s
        self._session: Any = None
        self._events: list[ExchangeEvent] = []
        self.signed: list[dict[str, Any]] = []
        # Per-key-index next nonce and lock. Equal trade/DMS indexes share one lock and one
        # counter so a single slot cannot race on nonce.
        self._nonce_next: dict[int, int] = {}
        self._nonce_locks: dict[int, asyncio.Lock] = {self.api_key_index: asyncio.Lock()}
        if self.dms_key_index not in self._nonce_locks:
            self._nonce_locks[self.dms_key_index] = asyncio.Lock()
        # OMS client_order_id (and the decimal-int form of the index) → (client_order_index, market_id).
        # Registered in sign_create / submit_order so query_order can match the venue integer,
        # not the OMS `lt…` hash, and can pass the official optional market_id.
        self._client_order_map: dict[str, tuple[int, int]] = {}

    def __repr__(self) -> str:
        return f"LighterExecution(dry_run={self.dry_run}, chain_id={self.chain_id}, rest={self.rest_url!r})"

    def _market(self, order: OrderSnapshot) -> int:
        listing = self.registry.listing(self.venue, order.request.canonical_symbol)
        if listing is None or listing.market_id is None:
            raise BusinessRejectError(self.venue, f"no Lighter market_id for {order.request.canonical_symbol}")
        return listing.market_id

    def _registered_market_ids(self) -> list[int]:
        ids: list[int] = []
        seen: set[int] = set()
        for sym in self.registry.symbols():
            listing = self.registry.listing(self.venue, sym)
            mid = None if listing is None else listing.market_id
            if mid is None or mid in seen:
                continue
            seen.add(mid)
            ids.append(mid)
        return ids

    def _register_client_order(self, order: OrderSnapshot) -> None:
        if order.client_order_index is None:
            return
        mid = self._market(order)
        pair = (int(order.client_order_index), int(mid))
        self._client_order_map[order.client_order_id] = pair
        self._client_order_map[str(order.client_order_index)] = pair

    def _query_match_key(self, client_order_id: str) -> tuple[str, list[int]]:
        """Return (venue match key, market_id candidates) for a query_order argument.

        Accepts the OMS ``lt…`` id or a decimal-int string of ``client_order_index``.
        The match key is ``str(client_order_index)`` when mapped so ``find_order`` can
        hit official ``Order.client_order_index`` (int64) and ``Order.client_order_id``
        (string). Market ids: the mapped market when known; otherwise official default
        255 (all markets) then each registered market.
        """
        mapped = self._client_order_map.get(client_order_id)
        if mapped is None:
            try:
                if client_order_id.isdecimal():
                    mapped = self._client_order_map.get(str(int(client_order_id)))
            except (TypeError, ValueError):
                mapped = None
        if mapped is not None:
            return str(mapped[0]), [mapped[1]]
        match_key = client_order_id
        if client_order_id.isdecimal():
            match_key = str(int(client_order_id))
        markets = [LIGHTER_ALL_MARKETS_MARKET_ID]
        for mid in self._registered_market_ids():
            if mid not in markets:
                markets.append(mid)
        return match_key, markets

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


    def _guard_order_expiry(self, order: OrderSnapshot) -> int:
        """IOC / market must use NilOrderExpiry (0). Other TIFs: official inclusive
        ``[now + 5 min, now + 30 days]`` (injected clock, integer ms)."""
        if order.request.tif is TimeInForce.IOC:
            return LIGHTER_NIL_ORDER_EXPIRY
        expiry = int(order.request.expiry_ms)
        now = self.clock.now_ms()
        lo = now + LIGHTER_MIN_ORDER_EXPIRY_PERIOD_MS
        hi = now + LIGHTER_MAX_ORDER_EXPIRY_PERIOD_MS
        if not lo <= expiry <= hi:
            raise BusinessRejectError(
                self.venue,
                f"order_expiry {expiry} outside official inclusive window [{lo}, {hi}] ms "
                f"(now+5min .. now+30d)",
                code=21711,
            )
        return expiry

    def sign_create(self, order: OrderSnapshot) -> dict[str, Any]:
        nonce, coi = self._require_nonce(order)
        if order.request.tif is TimeInForce.FOK:
            raise BusinessRejectError(self.venue, "Lighter has no FOK time-in-force")
        base, px = self._ints(order)
        order_expiry = self._guard_order_expiry(order)
        # Official lighter-go c2986f02: MarketOrder requires TIF ImmediateOrCancel,
        # OrderExpiry NilOrderExpiry (0), TriggerPrice 0. Price is the protection
        # (worst acceptable) limit, already tick-aligned by the caller. ReduceOnly
        # 0 or 1 is allowed. Non-IOC stays LimitOrder. LIMIT+IOC is also valid in
        # Validate() but RH testnet rejected it with official 62007 (see snapshot).
        if order.request.tif is TimeInForce.IOC:
            order_type = ORDER_TYPE_MARKET
        else:
            order_type = ORDER_TYPE_LIMIT
        tx_info = self.signer.sign_create_order(
            market_index=self._market(order), client_order_index=coi, base_amount=base, price=px,
            is_ask=0 if order.request.side is Side.BUY else 1,
            order_type=order_type, time_in_force=TIF_WIRE[order.request.tif],
            reduce_only=1 if order.request.reduce_only else 0, trigger_price=0,
            order_expiry=order_expiry,
            nonce=nonce, api_key_index=self.api_key_index, account_index=self.account_index,
        )
        rec = {"txType": TX_L2_CREATE_ORDER, "txInfo": tx_info, "nonce": nonce, "client_order_index": coi}
        self.signed.append({k: rec[k] for k in rec if k != "txInfo"})
        self._register_client_order(order)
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
        # Official: TIF 0 immediate, 1 scheduled (time in ms), 2 abort;
        # CancelAllMarketIndex 255 = NilMarketIndex (all markets; never a real id such as 4096).
        if deadline_ms is None:
            tif, time_ms = 2, 0
        else:
            tif, time_ms = 1, int(deadline_ms)
        tx_info = self.signer.sign_cancel_all_orders(
            time_in_force=tif, time=time_ms, cancel_all_market_index=LIGHTER_CANCEL_ALL_MARKET_INDEX, nonce=nonce,
            api_key_index=self.dms_key_index, account_index=self.account_index,
        )
        rec = {"txType": TX_L2_CANCEL_ALL_ORDERS, "txInfo": tx_info, "nonce": nonce,
               "api_key_index": self.dms_key_index, "timeInForce": tif, "time": time_ms}
        self.signed.append({k: rec[k] for k in rec if k != "txInfo"})
        return rec


    def _slot_lock(self, key_index: int) -> asyncio.Lock:
        lock = self._nonce_locks.get(key_index)
        if lock is None:
            lock = asyncio.Lock()
            self._nonce_locks[key_index] = lock
        return lock

    def _confirm_nonce(self, key_index: int, used: int) -> None:
        self._nonce_next[key_index] = used + 1

    def _invalidate_nonce(self, key_index: int) -> None:
        self._nonce_next.pop(key_index, None)

    async def _allocate_nonce(self, key_index: int, *, preferred: int | None = None) -> int:
        """Return the next nonce for ``key_index``.

        Live: on first use, ``GET /api/v1/nextNonce?account_index=&api_key_index=`` and
        cache official ``nonce``. After a successful send, the cache is ``used + 1``.
        An OMS-persisted ``preferred`` nonce is used only when it equals the venue next
        nonce (venue is the source of truth). Dry-run: no network; start each slot at 0
        and honour ``preferred`` when it is at least the local cursor.
        """
        if self.dry_run:
            cursor = self._nonce_next.get(key_index, 0)
            if preferred is not None:
                if not (0 <= preferred <= LIGHTER_MAX_NONCE):
                    raise BusinessRejectError(self.venue, f"nonce {preferred} outside 0..2^48-1")
                return preferred if preferred >= cursor else cursor
            return cursor
        if key_index not in self._nonce_next:
            body = await self._get("/api/v1/nextNonce", {
                "account_index": str(self.account_index),
                "api_key_index": str(key_index),
            })
            nxt = parse_next_nonce(body)
            if nxt is None:
                raise ExecutionError(self.venue, "GET /api/v1/nextNonce did not return official field nonce")
            if not (0 <= nxt <= LIGHTER_MAX_NONCE):
                raise BusinessRejectError(self.venue, f"nonce {nxt} outside 0..2^48-1")
            self._nonce_next[key_index] = nxt
        n = self._nonce_next[key_index]
        # Venue SoT: ignore a stale or skipped OMS hint; the snapshot is stamped by the caller.
        return n

    def _is_nonce_error(self, exc: ExecutionError) -> bool:
        code = _as_int_code(getattr(exc, "code", None))
        if code in LIGHTER_NONCE_ERROR_CODES:
            return True
        msg = str(exc).lower()
        return "invalid nonce" in msg or "account nonce not found" in msg or "nonce is not increasing" in msg

    def _should_invalidate_nonce(self, exc: BaseException) -> bool:
        if isinstance(exc, RetryableNetworkError):
            return True
        if isinstance(exc, ExecutionError):
            if self._is_nonce_error(exc):
                return True
            # Known non-nonce business reject: keep the slot at the unused nonce (not consumed).
            if isinstance(exc, BusinessRejectError) and exc.code is not None:
                return False
            # Unknown ExecutionError (no venue code, or unclassified): re-fetch nextNonce.
            return exc.code is None
        return True

    async def _submit_signed(self, rec: Mapping[str, Any], key_index: int) -> Any:
        """Send a signed tx and advance or invalidate the slot nonce under the per-slot lock."""
        if self.dry_run:
            self._confirm_nonce(key_index, int(rec["nonce"]))
            return rec
        try:
            out = await self._send_tx(rec)
        except Exception as exc:  # noqa: BLE001
            if self._should_invalidate_nonce(exc):
                self._invalidate_nonce(key_index)
            raise
        self._confirm_nonce(key_index, int(rec["nonce"]))
        return out

    async def _send_tx(self, rec: Mapping[str, Any]) -> Any:
        if self.dry_run:
            raise RuntimeError("dry-run: Lighter network disabled")
        self.guard.check_endpoint(self.venue, self.rest_url)
        self.guard.check_chain_id(self.venue, self.chain_id)
        try:
            import aiohttp
            if self._session is None:
                self._session = aiohttp.ClientSession()
            # Official sendTx: application/x-www-form-urlencoded fields tx_type, tx_info.
            # Optional price_protection defaults to true when omitted (official OpenAPI).
            async with self._session.post(
                self.rest_url + "/api/v1/sendTx",
                data={"tx_type": str(rec["txType"]), "tx_info": rec["txInfo"]},
                timeout=aiohttp.ClientTimeout(total=self.request_timeout_s),
            ) as resp:
                text = await resp.text()
                data: Any
                try:
                    data = dec_loads(text) if text else {}
                except json.JSONDecodeError:
                    data = {"raw": text}
                code = _as_int_code(data.get("code")) if isinstance(data, dict) else None
                if resp.status >= 400:
                    raise make_error(self.venue, text[:300], code=code, http_status=resp.status)
                if isinstance(data, dict) and code not in (None, 200):
                    raise make_error(self.venue, text[:300], code=code, http_status=resp.status)
                return data
        except ExecutionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise make_error(self.venue, f"{type(exc).__name__}: {exc}", exc=exc) from exc

    def _auth_token(self) -> str:
        deadline = int(self.clock.now_ms() // 1000) + AUTH_TOKEN_TTL_S
        return self.signer.create_auth_token(
            deadline_unix=deadline, api_key_index=self.api_key_index, account_index=self.account_index,
        )

    async def _get(self, path: str, params: dict[str, str], *, headers: dict[str, str] | None = None) -> Any:
        if self.dry_run:
            raise RuntimeError("dry-run: Lighter network disabled")
        self.guard.check_endpoint(self.venue, self.rest_url)
        try:
            import aiohttp
            if self._session is None:
                self._session = aiohttp.ClientSession()
            async with self._session.get(self.rest_url + path, params=params, headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=self.request_timeout_s)) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise make_error(self.venue, text[:300], http_status=resp.status)
                return dec_loads(text) if text else {}
        except ExecutionError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise make_error(self.venue, f"{type(exc).__name__}: {exc}", exc=exc) from exc

    def verify_signer_health(self) -> dict[str, Any]:
        """Mainnet: the local signer's ``/health`` must report chainId 304, singleKeyMode false, env mainnet and our
        two (distinct) key indexes. Testnet: no-op (behaviour unchanged). Raises :class:`EnvironmentViolation`."""
        if self.environment != MAINNET_ENV:
            return {}
        health_fn = getattr(self.signer, "health", None)
        if health_fn is None:
            raise EnvironmentViolation("mainnet Lighter needs a signer exposing /health (LocalHttpLighterSigner)")
        try:
            health = health_fn()
        except EnvironmentViolation:
            raise
        except Exception as exc:  # noqa: BLE001
            raise EnvironmentViolation(f"mainnet signer /health failed: {type(exc).__name__}") from exc
        check_mainnet_signer_health(health, trade_key_index=self.api_key_index, dms_key_index=self.dms_key_index)
        self._signer_health_ok = True
        return dict(health)

    def _require_ready(self) -> None:
        if not self._signer_health_ok:
            self.verify_signer_health()

    async def submit_order(self, order: OrderSnapshot) -> None:
        self._require_ready()
        async with self._slot_lock(self.api_key_index):
            n = await self._allocate_nonce(self.api_key_index, preferred=order.nonce)
            if order.nonce != n:
                # Frozen OMS snapshot: stamp the venue nonce in place so the same object can be persisted.
                object.__setattr__(order, "nonce", n)
            rec = self.sign_create(order)
            self._register_client_order(order)
            await self._submit_signed(rec, self.api_key_index)

    async def cancel_order(self, order: OrderSnapshot) -> None:
        self._require_ready()
        async with self._slot_lock(self.api_key_index):
            # Cancel is its own tx on the trade slot; do not reuse the create nonce.
            n = await self._allocate_nonce(self.api_key_index, preferred=order.cancel_nonce)
            if order.cancel_nonce != n:
                object.__setattr__(order, "cancel_nonce", n)
            rec = self.sign_cancel(order)
            await self._submit_signed(rec, self.api_key_index)

    def _order_list_params(self, market_id: int, *, inactive: bool) -> dict[str, str]:
        params = {
            "account_index": str(self.account_index),
            "market_id": str(market_id),
        }
        if inactive:
            params["limit"] = str(INACTIVE_ORDERS_LIMIT)
        return params

    def _stamp_caller_id(self, found: VenueOrderState | None, client_order_id: str) -> VenueOrderState | None:
        if found is None or found.client_order_id == client_order_id:
            return found
        return replace(found, client_order_id=client_order_id)

    async def query_order(self, client_order_id: str) -> QueryResult:
        if self.dry_run:
            return QueryResult(found=None, next_nonce=None)
        nxt_i: int | None = None
        try:
            nonce_body = await self._get("/api/v1/nextNonce", {
                "account_index": str(self.account_index), "api_key_index": str(self.api_key_index),
            })
            nxt_i = parse_next_nonce(nonce_body)
        except ExecutionError:
            nxt_i = None
        auth = {"Authorization": self._auth_token()}
        match_key, markets = self._query_match_key(client_order_id)
        found: VenueOrderState | None = None
        for mid in markets:
            active = await self._get("/api/v1/accountActiveOrders",
                                     self._order_list_params(mid, inactive=False), headers=auth)
            found = find_order(active, match_key)
            if found is not None:
                break
        if found is None:
            for mid in markets:
                inactive = await self._get("/api/v1/accountInactiveOrders",
                                           self._order_list_params(mid, inactive=True), headers=auth)
                found = find_order(inactive, match_key)
                if found is not None:
                    break
        return QueryResult(found=self._stamp_caller_id(found, client_order_id), next_nonce=nxt_i)

    async def poll_events(self, now_ms: int) -> list[ExchangeEvent]:
        ev, self._events = self._events, []
        return ev

    def ingest_ws_frame(self, frame: Mapping[str, Any]) -> list[ExchangeEvent]:
        evs = _parse_lighter_ws(frame)
        self._events.extend(evs)
        return evs

    async def query_positions(self) -> tuple[VenuePosition, ...]:
        if self.dry_run:
            return ()
        body = await self._get("/api/v1/account", {"by": "index", "value": str(self.account_index)})
        rows = parse_positions(body)
        return tuple(VenuePosition(self.venue, r["native_symbol"], r["qty"], r["entry_price"]) for r in rows)

    async def query_balances(self) -> tuple[VenueBalance, ...]:
        if self.dry_run:
            return ()
        body = await self._get("/api/v1/account", {"by": "index", "value": str(self.account_index)})
        rows = parse_balances(body)
        return tuple(VenueBalance(self.venue, r["asset"], r["total"], r["available"]) for r in rows)

    async def set_dead_man_switch(self, deadline_ms: int | None, *, nonce: int | None = None) -> DeadManAck:
        self._require_ready()
        async with self._slot_lock(self.dms_key_index):
            n = await self._allocate_nonce(self.dms_key_index, preferred=nonce)
            rec = self.sign_schedule_cancel(deadline_ms, n)
            await self._submit_signed(rec, self.dms_key_index)
            return DeadManAck(self.venue, deadline_ms, self.clock.now_ms())

    async def query_account_trades(self, *, market_id: int | None = None, limit: int = 50) -> dict[str, Any]:
        """GET official ``/api/v1/trades`` (auth required for master / sub accounts).

        ``sort_by=timestamp`` is required by the official schema. Dry-run returns an empty list
        and does not open a socket. On auth / network failure the caller may fall back to
        ``accountInactiveOrders``.
        """
        if self.dry_run:
            return {"code": 200, "trades": []}
        params = {
            "account_index": str(self.account_index),
            "sort_by": "timestamp",
            "sort_dir": "desc",
            "limit": str(limit),
        }
        if market_id is not None:
            params["market_id"] = str(market_id)
        return await self._get("/api/v1/trades", params, headers={"Authorization": self._auth_token()})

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



def fetch_public_json(url: str, *, guard: EnvironmentGuard, timeout_s: int = 10) -> Any:
    """Unauthenticated GET of a documented Lighter testnet URL. Used for orderBookDetails / orderBookOrders."""
    from urllib.request import Request, urlopen
    guard.check_endpoint(VenueId.LIGHTER, url)
    req = Request(url, method="GET", headers={"User-Agent": "trader-core-testnet-smoke"})
    with urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — host already EnvironmentGuard-checked
        raw = resp.read()
    return dec_loads(raw) if raw else {}


__all__ = ["MAINNET_CHAIN_ID", "check_mainnet_signer_health", "TESTNET_CHAIN_ID", "TESTNET_REST", "TESTNET_WS", "TX_L2_CANCEL_ALL_ORDERS", "TX_L2_CANCEL_ORDER",
           "TX_L2_CREATE_ORDER", "LighterExecution", "LighterSigner", "LocalHttpLighterSigner",
           "OfficialLighterSigner", "OfficialSignerNotAvailable", "RecordingSigner",
           "assert_loopback_signer_target", "fetch_public_json"]
