"""Sprint 6B: EnvironmentGuard mainnet mode — explicit hosts, chain ids, and testnet-mode compatibility."""
from __future__ import annotations

import pytest

from trader_core.exec_base import (ARCUS_MAINNET, ARCUS_TESTNET, DEPLOYMENT_PROFILES, DEPLOYMENT_PROFILES_BY_NAME,
                                   LIGHTER_MAINNET, LIGHTER_RH_TESTNET, MAINNET_HOSTS,
                                   MAINNET_PUBLIC_MARKET_DATA_HOSTS, EnvironmentGuard, EnvironmentViolation)
from trader_core.models import VenueId

A, H, L = VenueId.ARCUS, VenueId.HYPERLIQUID, VenueId.LIGHTER
MAIN = EnvironmentGuard("mainnet")
TEST = EnvironmentGuard()


def test_profiles_match_the_spec_and_are_registered() -> None:
    assert ARCUS_MAINNET == ARCUS_MAINNET.__class__("arcus_mainnet", A, "https://api.arcus.xyz",
                                                    "wss://api.arcus.xyz/v1/ws", None)
    assert LIGHTER_MAINNET == LIGHTER_MAINNET.__class__("lighter_mainnet", L, "https://mainnet.zklighter.elliot.ai",
                                                        "wss://mainnet.zklighter.elliot.ai/stream", 304)
    assert ARCUS_MAINNET in DEPLOYMENT_PROFILES and LIGHTER_MAINNET in DEPLOYMENT_PROFILES
    assert DEPLOYMENT_PROFILES_BY_NAME["lighter_mainnet"] is LIGHTER_MAINNET


def test_explicit_host_lists_are_exactly_what_we_expect() -> None:
    assert MAINNET_HOSTS == {A: frozenset({"api.arcus.xyz"}), L: frozenset({"mainnet.zklighter.elliot.ai"})}
    assert MAINNET_PUBLIC_MARKET_DATA_HOSTS == frozenset({"api.hyperliquid.xyz", "api.kraken.com"})


def test_mainnet_mode_accepts_only_the_mainnet_profiles() -> None:
    assert MAIN.check_deployment_profile(ARCUS_MAINNET) is ARCUS_MAINNET
    assert MAIN.check_deployment_profile(LIGHTER_MAINNET) is LIGHTER_MAINNET
    assert MAIN.check_bound_endpoints(L, LIGHTER_MAINNET.rest_url, LIGHTER_MAINNET.ws_url, 304) is LIGHTER_MAINNET
    assert MAIN.check_endpoint(L, "https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails")
    assert MAIN.check_endpoint(A, "https://api.arcus.xyz/v1/markets")
    for p in (ARCUS_TESTNET, LIGHTER_RH_TESTNET):
        with pytest.raises(EnvironmentViolation):
            MAIN.check_deployment_profile(p)


@pytest.mark.parametrize("venue,url", [
    (A, "https://api.testnet.arcus.xyz/v1/markets"), (L, "https://api.rh-testnet.lighter.xyz"),
    (L, "wss://api.testnet.lighter.xyz/stream"), (H, "https://api.hyperliquid-testnet.xyz/info"),
    (L, "https://api.rh.lighter.xyz"), (L, "wss://api.rh.lighter.xyz/stream"),      # RH mainnet: banned in all modes
    (L, "https://zklighter.elliot.ai"), (L, "https://evil.mainnet.zklighter.elliot.ai"),
    (A, "https://api.arcus.xyz.evil.com"), (A, "http://api.arcus.xyz"),
    (L, "https://api.arcus.xyz"), (A, "https://mainnet.zklighter.elliot.ai"),          # host bound to its venue
    (H, "https://api.hyperliquid.xyz/info"),               # HL is market data only, never an execution endpoint
    (A, "https://api.kraken.com/0/public/Ticker"),
])
def test_mainnet_mode_refuses_everything_else_for_execution(venue, url) -> None:
    with pytest.raises(EnvironmentViolation):
        MAIN.check_endpoint(venue, url)


def test_market_data_hosts_are_read_only_and_explicit() -> None:
    assert MAIN.check_market_data_endpoint("https://api.hyperliquid.xyz/info") == "api.hyperliquid.xyz"
    assert MAIN.check_market_data_endpoint("https://api.kraken.com/0/public/Ticker") == "api.kraken.com"
    assert MAIN.check_market_data_endpoint("wss://api.arcus.xyz/v1/ws", A) == "api.arcus.xyz"
    assert MAIN.check_market_data_endpoint("wss://mainnet.zklighter.elliot.ai/stream?readonly=true", L)
    for bad in ("https://api.binance.com/api/v3/depth", "https://api.hyperliquid-testnet.xyz/info",
                "https://api.rh.lighter.xyz/api/v1/orderBookDetails", "https://api.testnet.arcus.xyz/v1/markets"):
        with pytest.raises(EnvironmentViolation):
            MAIN.check_market_data_endpoint(bad)
    # testnet mode keeps the old behaviour: market data == check_endpoint (venue required, mainnet refused)
    with pytest.raises(EnvironmentViolation):
        TEST.check_market_data_endpoint("https://api.kraken.com/0/public/Ticker")
    with pytest.raises(EnvironmentViolation):
        TEST.check_market_data_endpoint("wss://api.arcus.xyz/v1/ws", A)
    assert TEST.check_market_data_endpoint("wss://api.testnet.arcus.xyz/v1/ws", A) == "api.testnet.arcus.xyz"


def test_chain_ids_per_mode() -> None:
    assert MAIN.check_chain_id(L, 304) == 304
    for bad in (300, 466324, 1, True, "304"):
        with pytest.raises(EnvironmentViolation):
            MAIN.check_chain_id(L, bad)
    assert TEST.check_chain_id(L, 300) == 300
    for bad in (304, 466324):
        with pytest.raises(EnvironmentViolation):
            TEST.check_chain_id(L, bad)


def test_testnet_mode_is_unchanged_and_refuses_mainnet_profiles() -> None:
    for p in (ARCUS_MAINNET, LIGHTER_MAINNET):
        with pytest.raises(EnvironmentViolation):
            TEST.check_deployment_profile(p)
    with pytest.raises(EnvironmentViolation):
        TEST.check_bound_endpoints(L, LIGHTER_MAINNET.rest_url, LIGHTER_MAINNET.ws_url, 304)
    assert TEST.check_deployment_profile(LIGHTER_RH_TESTNET) is LIGHTER_RH_TESTNET


def test_adapter_environment_must_match_the_guard_mode() -> None:
    class _Ad:
        venue, environment = A, "testnet"
    with pytest.raises(EnvironmentViolation):
        MAIN.check_adapter(_Ad(), ("https://api.arcus.xyz",))
    _Ad.environment = "mainnet"
    MAIN.check_adapter(_Ad(), ("https://api.arcus.xyz", "wss://api.arcus.xyz/v1/ws"))
    with pytest.raises(EnvironmentViolation):
        TEST.check_adapter(_Ad(), ("https://api.testnet.arcus.xyz",))
