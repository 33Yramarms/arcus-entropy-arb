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
``developers_getting-started_environments.md`` (mainnet ``mainnet.zklighter.elliot.ai`` chain 304, testnet
``api.testnet.lighter.xyz`` chain 300, Robinhood chain ``api.rh.lighter.xyz`` 466324).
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


REQUIRED_ENV = "testnet"
# Hard-coded mainnet deny list (a host is denied if it, or ANY parent domain of it, is listed).
MAINNET_DENIED_HOSTS: frozenset[str] = frozenset({
    "api.arcus.xyz",                       # Arcus mainnet REST / WS
    "api.hyperliquid.xyz", "hyperliquid.xyz",   # Hyperliquid mainnet (testnet is the separate hyperliquid-testnet.xyz)
    "mainnet.zklighter.elliot.ai", "zklighter.elliot.ai", "elliot.ai",   # Lighter mainnet REST / WS / explorer
    "api.rh.lighter.xyz", "rh.lighter.xyz",     # Lighter on Robinhood Chain (separate production exchange)
})
MAINNET_DENIED_CHAIN_IDS: frozenset[int] = frozenset({304, 466324})       # Lighter mainnet, Lighter-on-Robinhood
# Documented testnet hosts (positive allow list; anything else is refused too).
TESTNET_HOSTS: dict[VenueId, frozenset[str]] = {
    VenueId.ARCUS: frozenset({"api.testnet.arcus.xyz"}),
    VenueId.HYPERLIQUID: frozenset({"api.hyperliquid-testnet.xyz"}),
    VenueId.LIGHTER: frozenset({"api.testnet.lighter.xyz"}),
}
TESTNET_CHAIN_IDS: dict[VenueId, frozenset[int]] = {VenueId.LIGHTER: frozenset({300})}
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


class EnvironmentGuard:
    """Sprint 5B gate. ``EnvironmentGuard("testnet")`` or raise; then every endpoint / chain id goes through it."""

    def __init__(self, env: str) -> None:
        if not isinstance(env, str) or env != REQUIRED_ENV:
            raise EnvironmentViolation(f"env must be exactly {REQUIRED_ENV!r}, got {env!r}")
        self.env = env

    def check_endpoint(self, venue: VenueId, url: str) -> str:
        """Return the normalised host if ``url`` is a documented testnet host of ``venue``; raise otherwise."""
        _scheme, host = normalise_host(url)
        if is_mainnet_host(host):
            raise EnvironmentViolation(f"MAINNET endpoint refused for {venue.value}: {host}")
        if host not in TESTNET_HOSTS[venue]:
            raise EnvironmentViolation(f"{host} is not a documented {venue.value} testnet host "
                                       f"({sorted(TESTNET_HOSTS[venue])})")
        return host

    def check_chain_id(self, venue: VenueId, chain_id: Any) -> int:
        if not isinstance(chain_id, int) or isinstance(chain_id, bool):
            raise EnvironmentViolation(f"chain id must be an int, got {chain_id!r}")
        if chain_id in MAINNET_DENIED_CHAIN_IDS:
            raise EnvironmentViolation(f"MAINNET chain id {chain_id} refused for {venue.value}")
        allowed = TESTNET_CHAIN_IDS.get(venue)
        if allowed is None or chain_id not in allowed:
            raise EnvironmentViolation(f"chain id {chain_id} is not a documented {venue.value} testnet chain id")
        return chain_id

    def check_adapter(self, adapter: Any, endpoints: tuple[str, ...], chain_id: int | None = None) -> None:
        """Gate for a 5B adapter instance: its declared environment, every endpoint and (Lighter) chain id."""
        if getattr(adapter, "environment", None) != REQUIRED_ENV:
            raise EnvironmentViolation(f"adapter environment {getattr(adapter, 'environment', None)!r} != testnet")
        venue = adapter.venue
        if not endpoints:
            raise EnvironmentViolation("adapter declares no endpoint")
        for u in endpoints:
            self.check_endpoint(venue, u)
        if venue in TESTNET_CHAIN_IDS or chain_id is not None:
            self.check_chain_id(venue, chain_id)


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


__all__ = ["ALLOWED_SCHEMES", "MAINNET_DENIED_CHAIN_IDS", "MAINNET_DENIED_HOSTS", "RATE_LIMIT_CODES", "REDACTED",
           "REQUIRED_ENV", "SENSITIVE_KEY_PATTERNS", "TESTNET_CHAIN_IDS", "TESTNET_HOSTS", "BusinessRejectError",
           "DeadManAck", "EnvironmentGuard", "EnvironmentViolation", "ErrorCategory", "ExecutionAdapter",
           "ExecutionError", "RateLimitError", "RedactingFilter", "RetryableNetworkError", "VenueBalance",
           "VenuePosition", "classify_failure", "install_redaction", "is_mainnet_host", "make_error",
           "normalise_host", "redact"]
