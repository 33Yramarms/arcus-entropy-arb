"""Sprint 5A (3): unified async ExecutionAdapter protocol, error taxonomy, EnvironmentGuard mainnet hard lock and
log redaction. Pure: no network, no keys, no signing (a mock adapter only)."""
from __future__ import annotations

import asyncio
import io
import logging
from decimal import Decimal

import pytest

from trader_core import live_transport as lt
from trader_core.exec_base import (DEFAULT_LIGHTER_PROFILE, LIGHTER_ALLOWED_API_KEY_INDEXES,
                                   LIGHTER_CLASSIC_TESTNET, LIGHTER_RESERVED_API_KEY_INDEXES, LIGHTER_RH_TESTNET,
                                   MAINNET_DENIED_CHAIN_IDS, MAINNET_DENIED_HOSTS, MAINNET_DENIED_WSS, REDACTED,
                                   BusinessRejectError, DeadManAck, EnvironmentGuard, EnvironmentViolation,
                                   ErrorCategory, ExecutionAdapter, ExecutionError, RateLimitError, RedactingFilter,
                                   RetryableNetworkError, VenueBalance, VenuePosition, classify_failure,
                                   install_redaction, is_mainnet_host, make_error, normalise_host, redact,
                                   validate_lighter_api_key_index)
from trader_core.models import VenueId
from trader_core.oms import ExchangeGateway, QueryResult

A, H, L = VenueId.ARCUS, VenueId.HYPERLIQUID, VenueId.LIGHTER
D = Decimal


# ------------------------------------------------------------------ protocol
class MockAdapter:
    """In-memory stand-in (no venue). Records calls; answers are canned."""
    venue = L
    environment = "testnet"

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def submit_order(self, order) -> None:  # noqa: ANN001
        self.calls.append("submit")

    async def cancel_order(self, order) -> None:  # noqa: ANN001
        self.calls.append("cancel")

    async def query_order(self, client_order_id: str) -> QueryResult:
        self.calls.append("query")
        return QueryResult(None, next_nonce=7)

    async def poll_events(self, now_ms: int) -> list:
        return []

    async def query_positions(self) -> tuple[VenuePosition, ...]:
        return (VenuePosition(L, "BTC", D("-0.01"), D("60000")),)

    async def query_balances(self) -> tuple[VenueBalance, ...]:
        return (VenueBalance(L, "USDC", D(100), D(90)),)

    async def set_dead_man_switch(self, deadline_ms: int | None) -> DeadManAck:
        return DeadManAck(L, deadline_ms, 0)


def test_mock_conforms_and_incomplete_does_not() -> None:
    assert isinstance(MockAdapter(), ExecutionAdapter)

    class Partial:
        venue, environment = L, "testnet"

        async def submit_order(self, order) -> None: ...  # noqa: ANN001
    assert not isinstance(Partial(), ExecutionAdapter)


def test_protocol_methods_are_async_and_mirror_the_gateway() -> None:
    import inspect
    names = ("submit_order", "cancel_order", "query_order", "poll_events", "query_positions", "query_balances",
             "set_dead_man_switch")
    for n in names:
        assert inspect.iscoroutinefunction(getattr(ExecutionAdapter, n)), n
    for g in ("submit", "cancel", "query", "poll"):
        assert hasattr(ExchangeGateway, g) and any(n.startswith(g) for n in names)


def test_mock_round_trip_types() -> None:
    m = MockAdapter()

    async def go() -> tuple:
        await m.submit_order(None)
        q = await m.query_order("c1")
        return q, await m.query_positions(), await m.query_balances(), await m.set_dead_man_switch(None)
    q, pos, bal, ack = asyncio.run(go())
    assert q.next_nonce == 7 and pos[0].qty == D("-0.01") and bal[0].available == D(90) and ack.deadline_ms is None


def test_value_types_refuse_float() -> None:
    with pytest.raises(TypeError):
        VenuePosition(L, "BTC", 0.1)                                  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        VenueBalance(A, "USDG", D(1), 1.0)                            # type: ignore[arg-type]


# ------------------------------------------------------------------ error taxonomy
@pytest.mark.parametrize("kw,cat", [
    ({"http_status": 429}, ErrorCategory.RATE_LIMIT),
    ({"code": 23000}, ErrorCategory.RATE_LIMIT),
    ({"code": 21506}, ErrorCategory.RATE_LIMIT),
    ({"http_status": 503}, ErrorCategory.RETRYABLE_NETWORK),
    ({"http_status": 408}, ErrorCategory.RETRYABLE_NETWORK),
    ({"exc": TimeoutError()}, ErrorCategory.RETRYABLE_NETWORK),
    ({"exc": ConnectionResetError()}, ErrorCategory.RETRYABLE_NETWORK),
    ({}, ErrorCategory.RETRYABLE_NETWORK),                            # nothing came back: outcome unknown
    ({"http_status": 400}, ErrorCategory.BUSINESS_REJECT),
    ({"code": 71003}, ErrorCategory.BUSINESS_REJECT),                 # whitelisted-key market restriction
    ({"http_status": 200, "code": 21120}, ErrorCategory.BUSINESS_REJECT),
])
def test_classify_lighter(kw: dict, cat: ErrorCategory) -> None:
    assert classify_failure(L, **kw) is cat


def test_rate_limit_codes_are_per_venue() -> None:
    assert classify_failure(A, code=23000) is ErrorCategory.BUSINESS_REJECT
    assert classify_failure(H, http_status=429) is ErrorCategory.RATE_LIMIT


def test_make_error_types_and_retryability() -> None:
    e = make_error(A, "slow down", http_status=429, retry_after_ms=1_500)
    assert isinstance(e, RateLimitError) and e.retry_after_ms == 1_500 and e.retryable and "arcus" in str(e)
    n = make_error(H, "reset", exc=ConnectionResetError())
    assert isinstance(n, RetryableNetworkError) and n.retryable and n.category is ErrorCategory.RETRYABLE_NETWORK
    b = make_error(L, "bad", code=71003, http_status=200)
    assert isinstance(b, BusinessRejectError) and not b.retryable and b.code == 71003
    assert all(isinstance(x, ExecutionError) for x in (e, n, b))


# ------------------------------------------------------------------ EnvironmentGuard
def test_env_must_be_exactly_testnet() -> None:
    EnvironmentGuard("testnet")
    assert EnvironmentGuard().env == "testnet"                       # Sprint 6B: default stays testnet
    # Sprint 6B: "mainnet" is now an explicit, separately-tested mode (tests/test_mainnet_guard.py)
    for bad in ("MAINNET", "mainnet ", "Mainnet", "TESTNET", "testnet ", "", None, "prod", "paper"):
        with pytest.raises(EnvironmentViolation):
            EnvironmentGuard(bad)                                     # type: ignore[arg-type]


@pytest.mark.parametrize("venue,url", [
    (A, "wss://api.testnet.arcus.xyz/v1/ws"), (A, "https://api.testnet.arcus.xyz/v1/orders"),
    (H, "https://api.hyperliquid-testnet.xyz/info"), (H, "wss://API.Hyperliquid-Testnet.XYZ:443/ws"),
    (L, "https://api.testnet.lighter.xyz/api/v1/nextNonce"), (L, "wss://api.testnet.lighter.xyz./stream"),
    (L, "https://api.rh-testnet.lighter.xyz/api/v1/orderBookDetails"),
    (L, "wss://api.rh-testnet.lighter.xyz/stream"),
])
def test_documented_testnet_hosts_pass(venue: VenueId, url: str) -> None:
    assert EnvironmentGuard("testnet").check_endpoint(venue, url) in {"api.testnet.arcus.xyz",
                                                                       "api.hyperliquid-testnet.xyz",
                                                                       "api.testnet.lighter.xyz",
                                                                       "api.rh-testnet.lighter.xyz"}


MAINNET_TRICKS = [
    (A, "https://api.arcus.xyz/v1/orders"),
    (A, "HTTPS://API.ARCUS.XYZ/v1/orders"),                   # case
    (A, "https://api.arcus.xyz:443/v1"),                      # port
    (A, "https://api.arcus.xyz./v1"),                         # trailing dot
    (A, "https://api.arcus.xyz.../v1"),                       # many trailing dots
    (A, "wss://eu.api.arcus.xyz/ws"),                         # subdomain of a denied host
    (H, "https://api.hyperliquid.xyz/exchange-info"),
    (H, "wss://api.hyperliquid.xyz:8443/ws"),
    (H, "https://hyperliquid.xyz/info"),
    (H, "https://stats.hyperliquid.xyz/info"),
    (L, "https://mainnet.zklighter.elliot.ai/api/v1/orderBooks"),
    (L, "wss://MAINNET.zklighter.elliot.ai/stream"),
    (L, "https://foo.elliot.ai/"),
    (L, "https://api.rh.lighter.xyz/api/v1"),
    (L, "wss://api.rh.lighter.xyz/stream"),                   # Sprint 5C explicit RH mainnet WSS
    (L, "https://mainnet.lighter.xyz/"),                      # any 'mainnet' label
]


@pytest.mark.parametrize("venue,url", MAINNET_TRICKS)
def test_mainnet_hosts_refused(venue: VenueId, url: str) -> None:
    with pytest.raises(EnvironmentViolation, match="MAINNET"):
        EnvironmentGuard("testnet").check_endpoint(venue, url)


@pytest.mark.parametrize("url", [
    "https://user@api.testnet.arcus.xyz/",                    # userinfo
    "https://api.arcus.xyz@api.testnet.arcus.xyz/",           # userinfo pretending to be the host
    "https://api.testnet.arcus.xyz@api.arcus.xyz/",
    "https://api%2earcus.xyz/",                               # percent-encoding
    "http://api.testnet.arcus.xyz/",                          # plain http
    "ws://api.testnet.arcus.xyz/",
    "ftp://api.testnet.arcus.xyz/",
    "api.testnet.arcus.xyz/v1",                               # no scheme
    "//api.testnet.arcus.xyz/v1",
    "https://api.testnet.arcus.xyz:99999/",                   # bad port
    "https://api.testnet.arcus.xyz:abc/",
    "https://[::1]/", "https://127.0.0.1/", "https://10.0.0.8:443/",   # IP literals
    "https://api.testnet.arcus.xyz\\@api.arcus.xyz/",        # backslash
    "https://api.testnet.arcus.xyz /", "https://api.te\tstnet.arcus.xyz/",   # whitespace / control
    "https://аpi.testnet.arcus.xyz/",                         # Cyrillic 'а' homoglyph
    "https://localhost/", "https:///", "", "https://-bad-.arcus.xyz/",
])
def test_ambiguous_endpoints_fail_closed(url: str) -> None:
    with pytest.raises(EnvironmentViolation):
        EnvironmentGuard("testnet").check_endpoint(A, url)


def test_unknown_or_cross_venue_testnet_host_refused() -> None:
    g = EnvironmentGuard("testnet")
    with pytest.raises(EnvironmentViolation, match="not a documented"):
        g.check_endpoint(A, "https://api.testnet.lighter.xyz/")      # Lighter testnet host for the Arcus adapter
    with pytest.raises(EnvironmentViolation, match="not a documented"):
        g.check_endpoint(H, "https://api.hyperliquid-testnet.xyz.evil.com/")


def test_live_transport_market_data_urls_are_all_refused() -> None:
    """The read-only mainnet market-data URLs used by this repo can never pass the execution guard."""
    g = EnvironmentGuard("testnet")
    for v, url in {**lt.WS_URLS, H: lt.HL_INFO}.items():
        with pytest.raises(EnvironmentViolation):
            g.check_endpoint(v, url)
    with pytest.raises(EnvironmentViolation):
        g.check_endpoint(H, lt.HL_WS)


def test_normalise_and_parent_domain_matching() -> None:
    assert normalise_host("WSS://Api.Testnet.Arcus.XYZ.:443/v1?x=1#f") == ("wss", "api.testnet.arcus.xyz")
    assert is_mainnet_host("a.b.api.arcus.xyz") and not is_mainnet_host("api.testnet.arcus.xyz")
    assert not is_mainnet_host("notapi.arcus.xyz.example")        # suffix match is label-wise, not substring


@pytest.mark.parametrize("cid", [304, 466324])
def test_mainnet_chain_ids_refused(cid: int) -> None:
    assert cid in MAINNET_DENIED_CHAIN_IDS
    with pytest.raises(EnvironmentViolation, match="MAINNET"):
        EnvironmentGuard("testnet").check_chain_id(L, cid)


def test_chain_id_rules() -> None:
    g = EnvironmentGuard("testnet")
    assert g.check_chain_id(L, 300) == 300
    for bad in (301, "300", True, None, 300.0):
        with pytest.raises(EnvironmentViolation):
            g.check_chain_id(L, bad)
    with pytest.raises(EnvironmentViolation):
        g.check_chain_id(A, 300)                                     # no documented chain id for Arcus


def test_check_adapter() -> None:
    g = EnvironmentGuard("testnet")
    m = MockAdapter()
    g.check_adapter(m, ("wss://api.testnet.lighter.xyz/stream", "https://api.testnet.lighter.xyz/api/v1"), 300)
    with pytest.raises(EnvironmentViolation):
        g.check_adapter(m, ("https://api.testnet.lighter.xyz/",), 304)
    with pytest.raises(EnvironmentViolation):
        g.check_adapter(m, ("https://api.testnet.lighter.xyz/",))   # Lighter needs its chain id checked
    with pytest.raises(EnvironmentViolation):
        g.check_adapter(m, ())
    m.environment = "mainnet"
    with pytest.raises(EnvironmentViolation):
        g.check_adapter(m, ("https://api.testnet.lighter.xyz/",), 300)


def test_default_lighter_profile_is_rh_testnet_and_classic_is_kept() -> None:
    assert DEFAULT_LIGHTER_PROFILE is LIGHTER_RH_TESTNET
    assert DEFAULT_LIGHTER_PROFILE.rest_url == "https://api.rh-testnet.lighter.xyz"
    assert DEFAULT_LIGHTER_PROFILE.ws_url == "wss://api.rh-testnet.lighter.xyz/stream"
    assert DEFAULT_LIGHTER_PROFILE.chain_id == 300
    assert LIGHTER_CLASSIC_TESTNET.rest_url == "https://api.testnet.lighter.xyz"
    assert LIGHTER_CLASSIC_TESTNET.chain_id == 300  # shared; URLs distinguish the profiles
    g = EnvironmentGuard("testnet")
    assert g.check_deployment_profile(LIGHTER_RH_TESTNET).name == "lighter_rh_testnet"
    assert g.check_deployment_profile(LIGHTER_CLASSIC_TESTNET).name == "lighter_testnet"
    bound = g.check_bound_endpoints(L, LIGHTER_RH_TESTNET.rest_url, LIGHTER_RH_TESTNET.ws_url, 300)
    assert bound.name == "lighter_rh_testnet"
    with pytest.raises(EnvironmentViolation, match="single documented deployment profile"):
        g.check_bound_endpoints(L, LIGHTER_RH_TESTNET.rest_url, LIGHTER_CLASSIC_TESTNET.ws_url, 300)
    # mixed pair also refused via check_adapter
    with pytest.raises(EnvironmentViolation, match="single documented deployment profile"):
        g.check_adapter(MockAdapter(), (LIGHTER_RH_TESTNET.rest_url, LIGHTER_CLASSIC_TESTNET.ws_url), 300)


def test_rh_mainnet_wss_is_explicitly_denied() -> None:
    assert "api.rh.lighter.xyz" in MAINNET_DENIED_HOSTS
    assert "wss://api.rh.lighter.xyz/stream" in MAINNET_DENIED_WSS
    with pytest.raises(EnvironmentViolation, match="MAINNET"):
        EnvironmentGuard("testnet").check_endpoint(L, "wss://api.rh.lighter.xyz/stream")


@pytest.mark.parametrize("idx", [4, 156, 158, 254])
def test_allowed_lighter_api_key_indexes(idx: int) -> None:
    assert idx in LIGHTER_ALLOWED_API_KEY_INDEXES
    assert validate_lighter_api_key_index(idx) == idx


@pytest.mark.parametrize("idx", [0, 1, 2, 3, 157, 255, -1, 256, 300, True, "4", 4.0, None])
def test_reserved_or_invalid_lighter_api_key_indexes(idx: object) -> None:
    if isinstance(idx, int) and not isinstance(idx, bool):
        assert idx in LIGHTER_RESERVED_API_KEY_INDEXES or idx not in LIGHTER_ALLOWED_API_KEY_INDEXES
    with pytest.raises(EnvironmentViolation, match="usable Lighter API key index"):
        validate_lighter_api_key_index(idx)  # type: ignore[arg-type]


# ------------------------------------------------------------------ redaction
HEX64 = "ab" * 32


@pytest.mark.parametrize("raw,leak", [
    ('{"api_key": "AKIA-123456", "x": 1}', "AKIA-123456"),
    ("private_key=0x" + HEX64, HEX64),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456", "abcdefghijklmnopqrstuvwxyz123456"),
    ("'secret': 's3cr3t-value'", "s3cr3t-value"),
    ("password=hunter2&user=bob", "hunter2"),
    ("sig=" + "cd" * 65, "cd" * 65),
    ("random blob " + "0x" + "ef" * 40 + " end", "ef" * 40),
    ("seed_words: [alpha beta gamma]", "alpha beta gamma"),
])
def test_redact_masks_values(raw: str, leak: str) -> None:
    out = redact(raw)
    assert leak not in out and REDACTED in out and redact(out) == out


def test_redact_leaves_normal_text_alone() -> None:
    s = "order c-1 BTC buy 0.01 @ 60000 tx_hash_len=10 market_id=1"
    assert redact(s) == s


def _logger(name: str) -> tuple[logging.Logger, io.StringIO]:
    buf = io.StringIO()
    lg = logging.getLogger(name)
    lg.handlers.clear()
    lg.propagate = False
    h = logging.StreamHandler(buf)
    h.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    return lg, buf


def test_filter_redacts_args_and_tracebacks() -> None:
    lg, buf = _logger("t.redact")
    f = install_redaction(lg)
    assert isinstance(f, RedactingFilter)
    lg.info("headers %s", {"api_key": "KEY-ABCDEF"})
    try:
        raise ValueError("bad private_key=0x" + HEX64)
    except ValueError:
        lg.exception("boom token=tok_9876543210")
    out = buf.getvalue()
    assert "KEY-ABCDEF" not in out and HEX64 not in out and "tok_9876543210" not in out
    assert out.count(REDACTED) >= 3 and "ValueError" in out


def test_filter_survives_bad_format_string() -> None:
    lg, buf = _logger("t.redact2")
    install_redaction(lg)
    lg.warning("x %s %s", "api_key=ONLY_ONE_ARG")
    assert "ONLY_ONE_ARG" not in buf.getvalue()
