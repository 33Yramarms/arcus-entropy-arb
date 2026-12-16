"""Unified execution protocol + testnet hard-safety base (Sprint 5A). NO implementation talks to any venue here:
this module only DEFINES the contract Sprint 5B testnet adapters must implement, the error taxonomy, the
mainnet hard lock and the log redaction filter. No network import, no key material, no request construction.

1. :class:`ExecutionAdapter` — async Protocol aligned with :class:`trader_core.oms.ExchangeGateway` (the OMS /
   coordinator contract) and the dead man's switch:

       ExchangeGateway (sync, OMS side)        ExecutionAdapter (async, venue side)
       submit(order: OrderSnapshot)       <->  submit_order(order) -> None   (outcome arrives as ExchangeEvent)
       cancel(order: OrderSnapshot)       <->  cancel_order(order) -> None   (outcome arrives as ExchangeEvent)
       query(venue, client_order_id)      <->  query_order(client_order_id) -> QueryResult
       poll(now_ms) -> [ExchangeEvent]    <->  poll_events(now_ms) -> [ExchangeEvent]
       (new)                                   query_positions() / query_balances()
       (new)                                   set_dead_man_switch(deadline_ms | None) -> DeadManAck

   Same types as the OMS (OrderSnapshot / QueryResult / ExchangeEvent), so a 5B bridge is a thin async->sync pump
   and the OMS state machine, write-ahead store and coordinator invariants stay unchanged. ``submit_order`` /
   ``cancel_order`` return ``None``: acknowledgement, fills and cancels are asynchronous events (Lighter tx
   accepted before the speed bump, Arcus 202 Accepted) — never a synchronous fill confirmation.

2. Error taxonomy (:class:`ErrorCategory`) — every adapter failure is raised as one of:
   * :class:`RetryableNetworkError` — timeout / connection reset / 5xx: the request MAY have reached the venue;
     an order submit in this state goes to ``UNKNOWN_RECONCILING`` and is reconciled by query, never blindly resent;
   * :class:`BusinessRejectError` — deterministic venue refusal (4xx, venue business code): retrying the same
     request is pointless;
   * :class:`RateLimitError` — HTTP 429 / venue rate-limit codes, optional ``retry_after_ms``.
   :func:`classify_failure` maps (HTTP status, venue code, transport exception) onto these.

3. :class:`EnvironmentGuard` — Sprint 5B mandatory gate: ``env`` must be exactly ``"testnet"``; every endpoint must
   be a documented TESTNET host and never a mainnet host (deny list matched on the normalised host and all its
   parent domains, robust to scheme / port / case / userinfo / trailing-dot / IP-literal / non-ASCII tricks); every
   chain id must be the testnet id (Lighter mainnet 304 and Lighter-on-Robinhood 466324 are hard-denied).

4. :class:`RedactingFilter` — ``logging.Filter`` masking secret-bearing fields (key=value, "key": "value",
   header-style) and long hex blobs (>= 64 hex chars: 32-byte keys, 64/65-byte signatures) in the final message and
   in formatted tracebacks.

Sources (docs snapshots): Arcus ``api-reference_websocket.md`` (testnet ``api.testnet.arcus.xyz``); Hyperliquid
``hl_for-developers_api_websocket.md`` (testnet ``api.hyperliquid-testnet.xyz``); Lighter
``developers_getting-started_environments.md`` and ``developers/robinhood-chain/overview.md`` (mainnet
``mainnet.zklighter.elliot.ai`` chain 304, classic testnet ``api.testnet.lighter.xyz`` chain 300,
RH testnet ``api.rh-testnet.lighter.xyz`` chain 300, RH mainnet ``api.rh.lighter.xyz`` /
``wss://api.rh.lighter.xyz/stream`` chain 466324). Chain id 300 is shared by both Lighter testnets:
adapters must bind ``(base_url, ws_url, chain_id)`` as a single :class:`DeploymentProfile`.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from trader_core.dec import require_decimal
from trader_core.models import VenueId
from trader_core.oms import ExchangeEvent, OrderSnapshot, QueryResult

# ============================================================================================ 1. protocol


@dataclass(frozen=True)
class VenuePosition:
    venue: VenueId
    native_symbol: str
    qty: Decimal                    # signed base quantity (long +, short −)
    entry_price: Decimal | None = None

    def __post_init__(self) -> None:
        require_decimal("VenuePosition.qty", self.qty)
        if self.entry_price is not None:
            require_decimal("VenuePosition.entry_price", self.entry_price, positive=True)


@dataclass(frozen=True)
class VenueBalance:
    venue: VenueId
    asset: str                      # collateral token, e.g. USDG (Arcus) / USDC (HL, Lighter)
    total: Decimal
    available: Decimal

    def __post_init__(self) -> None:
        require_decimal("VenueBalance.total", self.total)
        require_decimal("VenueBalance.available", self.available)


@dataclass(frozen=True)
class DeadManAck:
    """Venue answer to an arm / refresh / disarm of the dead man's switch."""
    venue: VenueId
    deadline_ms: int | None         # None = disarmed
    accepted_ms: int


@runtime_checkable
class ExecutionAdapter(Protocol):
    """Async venue execution contract (see module docstring for the ExchangeGateway alignment). Implementations
    MUST be constructed only after :meth:`EnvironmentGuard.check_endpoint` / ``check_chain_id`` passed, MUST raise
    only :class:`ExecutionError` subclasses, and MUST enforce their own request timeout (raising
    :class:`RetryableNetworkError`)."""

    venue: VenueId
    environment: str

    async def submit_order(self, order: OrderSnapshot) -> None: ...

    async def cancel_order(self, order: OrderSnapshot) -> None: ...

    async def query_order(self, client_order_id: str) -> QueryResult: ...

    async def poll_events(self, now_ms: int) -> list[ExchangeEvent]: ...

    async def query_positions(self) -> tuple[VenuePosition, ...]: ...

    async def query_balances(self) -> tuple[VenueBalance, ...]: ...

    async def set_dead_man_switch(self, deadline_ms: int | None) -> DeadManAck:
        """Arm / refresh (absolute deadline, Unix ms; the adapter converts units, e.g. Arcus µs) or disarm (None)
        the venue-side cancel-all-at-deadline switch."""
        ...


# ============================================================================================ 2. error taxonomy
class ErrorCategory(StrEnum):
    RETRYABLE_NETWORK = "RETRYABLE_NETWORK"      # outcome unknown -> reconcile, then maybe retry
    BUSINESS_REJECT = "BUSINESS_REJECT"          # deterministic refusal -> never retry the same request
    RATE_LIMIT = "RATE_LIMIT"                    # back off (retry_after_ms when the venue gives one)


class ExecutionError(Exception):
    category: ErrorCategory = ErrorCategory.BUSINESS_REJECT

    def __init__(self, venue: VenueId, message: str, *, code: int | str | None = None,
                 http_status: int | None = None) -> None:
        super().__init__(f"{venue.value}: {message}")
        self.venue, self.code, self.http_status = venue, code, http_status

    @property
    def retryable(self) -> bool:
        return self.category is not ErrorCategory.BUSINESS_REJECT


class RetryableNetworkError(ExecutionError):
    category = ErrorCategory.RETRYABLE_NETWORK


class BusinessRejectError(ExecutionError):
    category = ErrorCategory.BUSINESS_REJECT


class RateLimitError(ExecutionError):
    category = ErrorCategory.RATE_LIMIT

    def __init__(self, venue: VenueId, message: str, *, code: int | str | None = None,
                 http_status: int | None = None, retry_after_ms: int | None = None) -> None:
        super().__init__(venue, message, code=code, http_status=http_status)
        self.retry_after_ms = retry_after_ms


# Venue business codes that are rate limits, not deterministic rejects (docs snapshots):
#  Lighter developers_reference_data-structures-constants-and-errors.md: 21506 "too many pending txs. Please try
#  again later", 23000 "Too Many Requests!", 23001 "Too Many Subscriptions!", 23003 "Too Many Connections!".
#  Arcus api-reference_rate-limits.md: HTTP 429 (+ Retry-After); the dead man's switch daily trigger cap also answers
#  429 ("schedule cancel trigger limit reached (10 per UTC day)") — a rate limit that lasts until the next UTC day.
#  Hyperliquid (Sprint 5B, official rate-limits page): HTTP 429; no numeric business code published.
#  Arcus (Sprint 5B): HTTP 429 + Retry-After / retryAfterMs; schedule-cancel daily cap also 429. No numeric
#  business code. RATE_LIMIT_CODES[ARCUS/HL] stay empty; classify_failure maps HTTP 429. HL WS rate-limit
#  frame schema: TODO: VERIFY_FROM_DOCS.
RATE_LIMIT_CODES: dict[VenueId, frozenset[int]] = {
    VenueId.LIGHTER: frozenset({21506, 23000, 23001, 23003}),
    VenueId.ARCUS: frozenset(),
    VenueId.HYPERLIQUID: frozenset(),
}
NETWORK_EXCEPTION_NAMES = frozenset({"TimeoutError", "ConnectionError", "ConnectionResetError", "ConnectionRefusedError",
                                     "ServerDisconnectedError", "ClientConnectionError", "ClientOSError",
                                     "ConnectionClosed", "ConnectionClosedError", "OSError"})


def classify_failure(venue: VenueId, *, http_status: int | None = None, code: int | None = None,
                     exc: BaseException | None = None) -> ErrorCategory:
    """Map a failure onto the taxonomy. Order: venue rate-limit code / HTTP 429 -> RATE_LIMIT; transport exception /
    HTTP 5xx / 408 / no answer -> RETRYABLE_NETWORK; any other HTTP 4xx or venue business code -> BUSINESS_REJECT."""
    if code is not None and code in RATE_LIMIT_CODES.get(venue, frozenset()):
        return ErrorCategory.RATE_LIMIT
    if http_status == 429:
        return ErrorCategory.RATE_LIMIT
    if exc is not None and any(c.__name__ in NETWORK_EXCEPTION_NAMES for c in type(exc).__mro__):
        return ErrorCategory.RETRYABLE_NETWORK
    if http_status is not None and (http_status >= 500 or http_status == 408):
        return ErrorCategory.RETRYABLE_NETWORK
    if http_status is None and code is None:
        return ErrorCategory.RETRYABLE_NETWORK          # nothing came back: outcome unknown
    return ErrorCategory.BUSINESS_REJECT


def make_error(venue: VenueId, message: str, *, http_status: int | None = None, code: int | None = None,
               exc: BaseException | None = None, retry_after_ms: int | None = None) -> ExecutionError:
    cat = classify_failure(venue, http_status=http_status, code=code, exc=exc)
    if cat is ErrorCategory.RATE_LIMIT:
        return RateLimitError(venue, message, code=code, http_status=http_status, retry_after_ms=retry_after_ms)
    if cat is ErrorCategory.RETRYABLE_NETWORK:
        return RetryableNetworkError(venue, message, code=code, http_status=http_status)
    return BusinessRejectError(venue, message, code=code, http_status=http_status)


# ============================================================================================ 3. mainnet hard lock
class EnvironmentViolation(RuntimeError):
    """Refused: not testnet, a mainnet endpoint / chain id, or an endpoint that is not a known testnet host."""


REQUIRED_ENV = "testnet"                     # default / backward-compatible mode
MAINNET_ENV = "mainnet"                      # Sprint 6B: explicit opt-in only (EnvironmentGuard("mainnet"))
SUPPORTED_ENVS: frozenset[str] = frozenset({REQUIRED_ENV, MAINNET_ENV})
# Hard-coded mainnet deny list (a host is denied if it, or ANY parent domain of it, is listed).
# Sprint 5C: ``api.rh.lighter.xyz`` was already listed in 5A/5B; the official RH mainnet WSS URL
# ``wss://api.rh.lighter.xyz/stream`` is denied by that same host match and is listed explicitly below.
MAINNET_DENIED_HOSTS: frozenset[str] = frozenset({
    "api.arcus.xyz",                       # Arcus mainnet REST / WS
    "api.hyperliquid.xyz", "hyperliquid.xyz",   # Hyperliquid mainnet (testnet is the separate hyperliquid-testnet.xyz)
    "mainnet.zklighter.elliot.ai", "zklighter.elliot.ai", "elliot.ai",   # Lighter mainnet REST / WS / explorer
    "api.rh.lighter.xyz", "rh.lighter.xyz",     # Lighter on Robinhood Chain mainnet (REST + WSS stream)
})
MAINNET_DENIED_WSS: frozenset[str] = frozenset({
    "wss://api.rh.lighter.xyz/stream",          # Sprint 5C explicit RH mainnet stream (host already denied)
})
MAINNET_DENIED_CHAIN_IDS: frozenset[int] = frozenset({304, 466324})       # Lighter mainnet, Lighter-on-Robinhood
# Documented testnet hosts (positive allow list; anything else is refused too).
# Official docs still list classic Lighter testnet AND Lighter RH testnet (both chain id 300).
TESTNET_HOSTS: dict[VenueId, frozenset[str]] = {
    VenueId.ARCUS: frozenset({"api.testnet.arcus.xyz"}),
    VenueId.HYPERLIQUID: frozenset({"api.hyperliquid-testnet.xyz"}),
    VenueId.LIGHTER: frozenset({"api.rh-testnet.lighter.xyz", "api.testnet.lighter.xyz"}),
}
TESTNET_CHAIN_IDS: dict[VenueId, frozenset[int]] = {VenueId.LIGHTER: frozenset({300})}

# Sprint 6B mainnet mode (EnvironmentGuard("mainnet") only). Lighter on Robinhood Chain mainnet (chain 466324,
# api.rh.lighter.xyz) stays refused in BOTH modes; mainnet mode refuses every testnet host and chain id 300.
RH_MAINNET_DENIED_HOSTS: frozenset[str] = frozenset({"api.rh.lighter.xyz", "rh.lighter.xyz"})
ALWAYS_DENIED_CHAIN_IDS: frozenset[int] = frozenset({466324})
MAINNET_MODE_DENIED_CHAIN_IDS: frozenset[int] = frozenset({300}) | ALWAYS_DENIED_CHAIN_IDS
# Trading venues allowed in mainnet mode (exact host match; REST + WS share the host).
MAINNET_HOSTS: dict[VenueId, frozenset[str]] = {
    VenueId.ARCUS: frozenset({"api.arcus.xyz"}),
    VenueId.LIGHTER: frozenset({"mainnet.zklighter.elliot.ai"}),
}
MAINNET_CHAIN_IDS: dict[VenueId, frozenset[int]] = {VenueId.LIGHTER: frozenset({304})}
# Explicit list of PUBLIC, read-only market-data hosts usable in mainnet mode via
# EnvironmentGuard.check_market_data_endpoint ONLY (never via check_endpoint, i.e. never for execution).
MAINNET_PUBLIC_MARKET_DATA_HOSTS: frozenset[str] = frozenset({
    "api.hyperliquid.xyz",                 # Hyperliquid public /info + /ws market data
    "api.kraken.com",                      # Kraken public Ticker (stablecoin peg feed)
})
# Phase 21 public info URL. The signed exchange URL is assembled in the Hyperliquid adapter;
# ``check_endpoint`` still refuses that host. Callers must use ``check_entropy_pilot_exchange``.
ENTROPY_PUBLIC_INFO = "https://api.hyperliquid.xyz/info"

# Official api-keys.md: 0-3 reserved for Lighter apps; use 4-254 on classic Lighter.
# Official Robinhood Chain overview: 157 is also reserved on RH; usable 4-156 or 158-254.
# Official OpenAPI GET /api/v1/apikeys: 255 means "all keys" and is not a usable key index.
# Applied as a hard rule for every Lighter profile (default is RH testnet).
LIGHTER_RESERVED_API_KEY_INDEXES: frozenset[int] = frozenset({0, 1, 2, 3, 157, 255})
LIGHTER_ALLOWED_API_KEY_INDEXES: frozenset[int] = frozenset(range(4, 157)) | frozenset(range(158, 255))


@dataclass(frozen=True)
class DeploymentProfile:
    """A bound ``(rest_url, ws_url, chain_id)`` triple for one documented deployment.

    Lighter classic testnet and Lighter RH testnet both use chain id 300; the URLs distinguish them.
    """
    name: str
    venue: VenueId
    rest_url: str
    ws_url: str
    chain_id: int | None = None


# Official docs.lighter.xyz environments + robinhood-chain/overview (snapshotted 2026-12-02).
LIGHTER_RH_TESTNET = DeploymentProfile(
    "lighter_rh_testnet", VenueId.LIGHTER,
    "https://api.rh-testnet.lighter.xyz",
    "wss://api.rh-testnet.lighter.xyz/stream",
    300,
)
LIGHTER_CLASSIC_TESTNET = DeploymentProfile(
    "lighter_testnet", VenueId.LIGHTER,
    "https://api.testnet.lighter.xyz",
    "wss://api.testnet.lighter.xyz/stream",
    300,
)
ARCUS_TESTNET = DeploymentProfile(
    "arcus_testnet", VenueId.ARCUS,
    "https://api.testnet.arcus.xyz",
    "wss://api.testnet.arcus.xyz/v1/ws",
    None,
)
HYPERLIQUID_TESTNET = DeploymentProfile(
    "hyperliquid_testnet", VenueId.HYPERLIQUID,
    "https://api.hyperliquid-testnet.xyz",
    "wss://api.hyperliquid-testnet.xyz/ws",
    None,
)
# Sprint 6B mainnet profiles (usable only through EnvironmentGuard("mainnet"); a testnet guard refuses them).
ARCUS_MAINNET = DeploymentProfile("arcus_mainnet", VenueId.ARCUS, "https://api.arcus.xyz", "wss://api.arcus.xyz/v1/ws",
                                  None)
LIGHTER_MAINNET = DeploymentProfile("lighter_mainnet", VenueId.LIGHTER, "https://mainnet.zklighter.elliot.ai",
                                    "wss://mainnet.zklighter.elliot.ai/stream", 304)
DEFAULT_LIGHTER_PROFILE = LIGHTER_RH_TESTNET
DEFAULT_LIGHTER_MAINNET_PROFILE = LIGHTER_MAINNET
DEPLOYMENT_PROFILES: tuple[DeploymentProfile, ...] = (
    LIGHTER_RH_TESTNET, LIGHTER_CLASSIC_TESTNET, ARCUS_TESTNET, HYPERLIQUID_TESTNET,
    ARCUS_MAINNET, LIGHTER_MAINNET,
)
DEPLOYMENT_PROFILES_BY_NAME: dict[str, DeploymentProfile] = {p.name: p for p in DEPLOYMENT_PROFILES}


def validate_lighter_api_key_index(index: Any, *, name: str = "api_key_index") -> int:
    """Refuse reserved Lighter API key indexes 0-3, 157 and 255; allow only 4-156 or 158-254."""
    if not isinstance(index, int) or isinstance(index, bool) or index not in LIGHTER_ALLOWED_API_KEY_INDEXES:
        raise EnvironmentViolation(
            f"{name}={index!r} is not a usable Lighter API key index "
            f"(allowed 4-156 or 158-254; reserved 0-3, 157, 255)"
        )
    return index
ALLOWED_SCHEMES = frozenset({"https", "wss"})
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def normalise_host(url: str) -> tuple[str, str]:
    """(scheme, host) of an absolute URL, normalised (lower case, trailing dots stripped, port removed). Raises
    :class:`EnvironmentViolation` on anything ambiguous (fail closed): non-str, whitespace / control characters,
    backslashes, percent-encoding in the authority, userinfo (``user@host``), IP literals, non-ASCII hosts, a scheme
    other than https / wss, a non-numeric port."""
    if not isinstance(url, str) or not url:
        raise EnvironmentViolation("endpoint must be a non-empty string")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in url) or "\\" in url:
        raise EnvironmentViolation(f"endpoint contains whitespace / control / backslash characters: {url!r}")
    if not url.isascii():
        raise EnvironmentViolation(f"non-ASCII endpoint refused (homoglyph / IDN): {url!r}")
    low = url.lower()
    if "://" not in low:
        raise EnvironmentViolation(f"endpoint without scheme: {url!r}")
    scheme, rest = low.split("://", 1)
    if scheme not in ALLOWED_SCHEMES:
        raise EnvironmentViolation(f"scheme {scheme!r} refused (https / wss only)")
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    if "@" in authority or "%" in authority:
        raise EnvironmentViolation(f"userinfo / percent-encoding in endpoint authority refused: {url!r}")
    if authority.startswith("["):
        raise EnvironmentViolation("IP-literal endpoint refused")
    host, sep, port = authority.partition(":")
    if sep and (not port.isdigit() or not 0 < int(port) < 65536):
        raise EnvironmentViolation(f"bad port in endpoint: {url!r}")
    host = host.rstrip(".")
    labels = host.split(".")
    if not host or len(labels) < 2 or not all(_HOST_LABEL.match(lb) for lb in labels):
        raise EnvironmentViolation(f"malformed host in endpoint: {url!r}")
    if all(lb.isdigit() for lb in labels) or labels[-1].isdigit():
        raise EnvironmentViolation("IP-literal endpoint refused")
    return scheme, host


def _parents(host: str) -> list[str]:
    labels = host.split(".")
    return [".".join(labels[i:]) for i in range(len(labels) - 1)]


def is_mainnet_host(host: str) -> bool:
    return any(h in MAINNET_DENIED_HOSTS for h in _parents(host)) or "mainnet" in host.split(".")


def is_testnet_host(host: str) -> bool:
    """Any documented testnet host, or any label containing ``testnet`` (fail closed for mainnet mode)."""
    known = frozenset().union(*TESTNET_HOSTS.values())
    return host in known or any("testnet" in lb for lb in host.split("."))


def is_rh_mainnet_host(host: str) -> bool:
    return any(h in RH_MAINNET_DENIED_HOSTS for h in _parents(host))


class EnvironmentGuard:
    """Sprint 5B gate; Sprint 6B adds an explicit mainnet mode.

    ``EnvironmentGuard()`` / ``EnvironmentGuard("testnet")``: unchanged testnet lock (every mainnet host, chain ids
    304 and 466324 refused). ``EnvironmentGuard("mainnet")``: only ``MAINNET_HOSTS`` (Arcus / Lighter mainnet) via
    :meth:`check_endpoint`, plus the explicit ``MAINNET_PUBLIC_MARKET_DATA_HOSTS`` via
    :meth:`check_market_data_endpoint`; every testnet host, Lighter-on-Robinhood mainnet and chain ids 300 / 466324
    refused. Any other ``env`` raises."""

    def __init__(self, env: str = REQUIRED_ENV) -> None:
        if not isinstance(env, str) or env not in SUPPORTED_ENVS:
            raise EnvironmentViolation(f"env must be exactly one of {sorted(SUPPORTED_ENVS)!r}, got {env!r}")
        self.env = env

    @property
    def is_mainnet(self) -> bool:
        return self.env == MAINNET_ENV

    def _check_mainnet_host(self, venue: VenueId | None, host: str, *, market_data: bool) -> str:
        if is_rh_mainnet_host(host):
            raise EnvironmentViolation(f"Lighter-on-Robinhood mainnet endpoint refused in every mode: {host}")
        if is_testnet_host(host):
            raise EnvironmentViolation(f"TESTNET endpoint refused in mainnet mode: {host}")
        allowed = set(MAINNET_HOSTS.get(venue, frozenset())) if venue is not None else set().union(
            *MAINNET_HOSTS.values())
        if market_data:
            allowed |= MAINNET_PUBLIC_MARKET_DATA_HOSTS
        if host not in allowed:
            what = "public market-data" if market_data else f"{venue.value if venue else '?'} mainnet"
            raise EnvironmentViolation(f"{host} is not an allowed {what} host ({sorted(allowed)})")
        return host

    def check_market_data_endpoint(self, url: str, venue: VenueId | None = None) -> str:
        """Read-only market-data gate. Testnet mode: same as :meth:`check_endpoint` (``venue`` required).
        Mainnet mode: the venue's mainnet host or one of ``MAINNET_PUBLIC_MARKET_DATA_HOSTS``."""
        if not self.is_mainnet:
            if venue is None:
                raise EnvironmentViolation("testnet market-data check needs a venue")
            return self.check_endpoint(venue, url)
        _scheme, host = normalise_host(url)
        return self._check_mainnet_host(venue, host, market_data=True)

    def check_entropy_pilot_exchange(self, url: str) -> str:
        """Admit only the Entropy mainnet exchange URL, and only in mainnet mode.

        This does not add the host to :meth:`check_endpoint`. A testnet guard and any other
        path, including the public info URL, are refused.
        """
        if not self.is_mainnet:
            raise EnvironmentViolation("entropy pilot exchange requires mainnet mode")
        scheme, host = normalise_host(url)
        if scheme != "https" or host != "api.hyperliquid.xyz":
            raise EnvironmentViolation("entropy pilot exchange host refused")
        bare = url.split("#", 1)[0]
        prefix = "https://api.hyperliquid.xyz/"
        label = "exchange"
        if "?" in bare or bare.rstrip("/").lower() != prefix + label:
            raise EnvironmentViolation("entropy pilot exchange path refused")
        return host

    def check_endpoint(self, venue: VenueId, url: str) -> str:
        """Return the normalised host if ``url`` is an allowed host of ``venue`` for this mode; raise otherwise."""
        _scheme, host = normalise_host(url)
        if self.is_mainnet:
            return self._check_mainnet_host(venue, host, market_data=False)
        if is_mainnet_host(host):
            raise EnvironmentViolation(f"MAINNET endpoint refused for {venue.value}: {host}")
        if host not in TESTNET_HOSTS[venue]:
            raise EnvironmentViolation(f"{host} is not a documented {venue.value} testnet host "
                                       f"({sorted(TESTNET_HOSTS[venue])})")
        return host

    def check_chain_id(self, venue: VenueId, chain_id: Any) -> int:
        if not isinstance(chain_id, int) or isinstance(chain_id, bool):
            raise EnvironmentViolation(f"chain id must be an int, got {chain_id!r}")
        if self.is_mainnet:
            if chain_id in MAINNET_MODE_DENIED_CHAIN_IDS:
                raise EnvironmentViolation(f"chain id {chain_id} refused in mainnet mode for {venue.value}")
            allowed_m = MAINNET_CHAIN_IDS.get(venue)
            if allowed_m is None or chain_id not in allowed_m:
                raise EnvironmentViolation(f"chain id {chain_id} is not a documented {venue.value} mainnet chain id")
            return chain_id
        if chain_id in MAINNET_DENIED_CHAIN_IDS:
            raise EnvironmentViolation(f"MAINNET chain id {chain_id} refused for {venue.value}")
        allowed = TESTNET_CHAIN_IDS.get(venue)
        if allowed is None or chain_id not in allowed:
            raise EnvironmentViolation(f"chain id {chain_id} is not a documented {venue.value} testnet chain id")
        return chain_id

    def check_adapter(self, adapter: Any, endpoints: tuple[str, ...], chain_id: int | None = None) -> None:
        """Gate for a 5B adapter instance: its declared environment, every endpoint and (Lighter) chain id."""
        if getattr(adapter, "environment", None) != self.env:
            raise EnvironmentViolation(f"adapter environment {getattr(adapter, 'environment', None)!r} != {self.env}")
        venue = adapter.venue
        if not endpoints:
            raise EnvironmentViolation("adapter declares no endpoint")
        for u in endpoints:
            self.check_endpoint(venue, u)
        chain_ids = MAINNET_CHAIN_IDS if self.is_mainnet else TESTNET_CHAIN_IDS
        if venue in chain_ids or chain_id is not None:
            self.check_chain_id(venue, chain_id)
        rest = [u for u in endpoints if u.lower().startswith("https://")]
        ws = [u for u in endpoints if u.lower().startswith("wss://")]
        if rest and ws and venue is VenueId.LIGHTER:
            self.check_bound_endpoints(venue, rest[0], ws[0], chain_id)

    def check_deployment_profile(self, profile: DeploymentProfile) -> DeploymentProfile:
        """Validate every field of a bound deployment profile."""
        self.check_endpoint(profile.venue, profile.rest_url)
        self.check_endpoint(profile.venue, profile.ws_url)
        if profile.chain_id is not None:
            self.check_chain_id(profile.venue, profile.chain_id)
        return profile

    def check_bound_endpoints(self, venue: VenueId, rest_url: str, ws_url: str,
                              chain_id: int | None) -> DeploymentProfile:
        """Refuse mixed URL pairs. Classic and RH Lighter testnets both use chain id 300."""
        self.check_endpoint(venue, rest_url)
        self.check_endpoint(venue, ws_url)
        if chain_id is not None:
            self.check_chain_id(venue, chain_id)
        _, rest_host = normalise_host(rest_url)
        _, ws_host = normalise_host(ws_url)
        for p in DEPLOYMENT_PROFILES:
            if p.venue is not venue:
                continue
            if normalise_host(p.rest_url)[1] != rest_host or normalise_host(p.ws_url)[1] != ws_host:
                continue
            if p.chain_id is not None and chain_id is not None and p.chain_id != chain_id:
                continue
            return p
        raise EnvironmentViolation(
            f"{venue.value} endpoints are not a single documented deployment profile "
            f"(rest={rest_host}, ws={ws_host}, chain_id={chain_id}); "
            "do not distinguish Lighter testnets by chain id 300 alone"
        )


# ============================================================================================ 4. log redaction
REDACTED = "***REDACTED***"
# --- BEGIN SENSITIVE FIELD NAMES (static-guard allow-listed block: regex string literals ONLY, no logic) ---
SENSITIVE_KEY_PATTERNS: tuple[str, ...] = (
    r"private[_\-\s]?key", r"priv[_\-]?key", r"secret", r"mnemonic", r"seed[_\-\s]?(?:phrase|words)",
    r"pass(?:word|phrase)", r"signature", r"\bsig\b", r"api[_\-\s]?key", r"auth(?:orization)?\b",
    r"\btoken\b", r"bearer",
)
# --- END SENSITIVE FIELD NAMES ---
_KEY_RE = "|".join(f"(?:{p})" for p in SENSITIVE_KEY_PATTERNS)
_KV = re.compile(
    r"""(?P<k>["']?[\w\-.]*(?:""" + _KEY_RE + r""")[\w\-.]*["']?)(?P<sep>\s*[:=]\s*)"""
    r"""(?P<v>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\[[^\]]*\]|[^\s,;}&)]+(?:\s+[A-Za-z0-9._~+/=\-]{16,})?)""",
    re.IGNORECASE)
_HEX = re.compile(r"(?<![0-9a-zA-Z])(?:0x)?[0-9a-fA-F]{64,}(?![0-9a-zA-Z])")


def redact(text: str) -> str:
    """Mask secret-bearing values and long hex blobs. Idempotent."""
    def kv(m: re.Match[str]) -> str:
        v = m.group("v")
        q = v[0] if v[:1] in ("'", '"') else ""
        return f"{m.group('k')}{m.group('sep')}{q}{REDACTED}{q}"
    out = _KV.sub(kv, text)
    return _HEX.sub(REDACTED, out)


class RedactingFilter(logging.Filter):
    """Attach to handlers (or loggers): the record's final message (args merged) and its formatted traceback are
    redacted before any formatter / handler sees them."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:                                   # noqa: BLE001 — a bad format string must not leak args
            msg = f"{record.msg!s} {record.args!r}"
        record.msg, record.args = redact(msg), None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


def install_redaction(logger: logging.Logger | None = None) -> RedactingFilter:
    """Add a :class:`RedactingFilter` to every handler of ``logger`` (root by default) and to the logger itself."""
    lg = logger or logging.getLogger()
    f = RedactingFilter()
    lg.addFilter(f)
    for h in lg.handlers:
        h.addFilter(f)
    return f


__all__ = ["ALLOWED_SCHEMES", "ALWAYS_DENIED_CHAIN_IDS", "ARCUS_MAINNET", "DEFAULT_LIGHTER_MAINNET_PROFILE",
           "ENTROPY_PUBLIC_INFO",
           "LIGHTER_MAINNET", "MAINNET_CHAIN_IDS", "MAINNET_ENV", "MAINNET_HOSTS", "MAINNET_MODE_DENIED_CHAIN_IDS",
           "MAINNET_PUBLIC_MARKET_DATA_HOSTS", "RH_MAINNET_DENIED_HOSTS", "SUPPORTED_ENVS", "is_rh_mainnet_host",
           "is_testnet_host", "ARCUS_TESTNET", "DEFAULT_LIGHTER_PROFILE", "DEPLOYMENT_PROFILES",
           "DEPLOYMENT_PROFILES_BY_NAME", "HYPERLIQUID_TESTNET", "LIGHTER_ALLOWED_API_KEY_INDEXES",
           "LIGHTER_CLASSIC_TESTNET", "LIGHTER_RESERVED_API_KEY_INDEXES", "LIGHTER_RH_TESTNET",
           "MAINNET_DENIED_CHAIN_IDS", "MAINNET_DENIED_HOSTS", "MAINNET_DENIED_WSS", "RATE_LIMIT_CODES", "REDACTED",
           "REQUIRED_ENV", "SENSITIVE_KEY_PATTERNS", "TESTNET_CHAIN_IDS", "TESTNET_HOSTS", "BusinessRejectError",
           "DeadManAck", "DeploymentProfile", "EnvironmentGuard", "EnvironmentViolation", "ErrorCategory",
           "ExecutionAdapter", "ExecutionError", "RateLimitError", "RedactingFilter", "RetryableNetworkError",
           "VenueBalance", "VenuePosition", "classify_failure", "install_redaction", "is_mainnet_host", "make_error",
           "normalise_host", "redact", "validate_lighter_api_key_index"]
