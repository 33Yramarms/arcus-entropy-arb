"""Phase 19: mainnet URL refusal, per-venue skips, and a mocked order lifecycle."""
from __future__ import annotations

from pathlib import Path

import pytest

from trader_core.exec_base import ARCUS_TESTNET, HYPERLIQUID_TESTNET, LIGHTER_RH_TESTNET
from trader_core.testnet_verifier import (
    EXECUTE_TESTNET, FAILED, PASSED, READ_ONLY, READ_ONLY_OK, SKIPPED_NO_CREDENTIALS, TESTNET_UNAVAILABLE,
    MainnetBlocked, MainnetUrlGuard, hyperliquid_info_user, render_text, summarize_lighter_tx,
    verify_venues,
)


class Tick:
    def __init__(self) -> None:
        self.n = 0

    def now_ms(self) -> int:
        self.n += 5
        return self.n


class Lifecycle:
    def __init__(self, *, fill: str = "0", place_ok: bool = True) -> None:
        self.calls: list[str] = []
        self.fill = fill
        self.place_ok = place_ok
        self.queries = 0

    def place(self) -> dict[str, object]:
        self.calls.append("place")
        return {"ok": self.place_ok, "status": "submitted" if self.place_ok else "rejected", "filled_qty": "0"}

    def query(self) -> dict[str, object]:
        self.calls.append("query")
        self.queries += 1
        if self.queries == 1:
            return {"ok": True, "status": "open", "filled_qty": self.fill}
        return {"ok": True, "status": "canceled", "filled_qty": self.fill}

    def cancel(self) -> dict[str, object]:
        self.calls.append("cancel")
        return {"ok": True, "status": "cancel_sent", "filled_qty": "0"}


def _venue(name: str):
    from trader_core.models import VenueId
    return {"arcus": VenueId.ARCUS, "entropy": VenueId.HYPERLIQUID, "lighter": VenueId.LIGHTER}[name]


def _ok_probe(venue: str, url: str, guard: MainnetUrlGuard) -> str:
    guard.check_endpoint(_venue(venue), url)
    return f"public {venue}"


def test_mainnet_urls_abort_before_any_probe() -> None:
    seen: list[str] = []

    def probe(venue: str, url: str, guard: MainnetUrlGuard) -> str:
        seen.append(venue)
        return "should not run"

    for url in (
            "https://api.arcus.xyz/v1/markets",
            "https://api.hyperliquid.xyz/info",
            "https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails",
            "http://api.testnet.arcus.xyz/v1/markets",
            "https://example.com/info",
    ):
        venue = "entropy" if "hyperliquid.xyz" in url or url.endswith("/info") else "arcus"
        if "zklighter" in url:
            venue = "lighter"
        with pytest.raises(MainnetBlocked):
            verify_venues((venue,), execute=False, environ={}, clock=Tick(), public_probe=probe,
                          endpoints={venue: url})
    assert seen == []


def test_mainnet_env_file_and_config_are_refused_unread() -> None:
    guard = MainnetUrlGuard()
    assert guard.env == "testnet"
    for raw in ("/tmp/.env.mainnet", "~/.env.mainnet", "/home/ops/.env.mainnet"):
        with pytest.raises(MainnetBlocked):
            guard.assert_env_file(Path(raw))
    with pytest.raises(MainnetBlocked):
        guard.assert_process_env({"ARCUS_MAINNET_SK": "not-a-secret"})
    with pytest.raises(MainnetBlocked):
        guard.assert_process_env({"NOTE": "https://api.arcus.xyz/v1/markets"})
    guard.assert_env_file(Path("/tmp/.env"))
    guard.assert_process_env({"ARCUS_TESTNET_SK": "abc", "HL_TESTNET_AGENT_SK": "abc"})


def test_read_only_records_are_independent_and_send_nothing() -> None:
    def probe(venue: str, url: str, guard: MainnetUrlGuard) -> str:
        if venue == "arcus":
            raise OSError("connection refused")
        if venue == "lighter":
            err = OSError("status")
            err.code = 503  # type: ignore[attr-defined]
            raise err
        return "public allMids"

    def boom(_venue: str) -> Lifecycle:
        raise AssertionError("read-only must not build an order client")

    report = verify_venues(("arcus", "entropy", "lighter"), execute=False, environ={
        "ARCUS_TESTNET_SK": "", "HL_TESTNET_AGENT_SK": "abc", "HL_TESTNET_ACCOUNT_ADDRESS": "0xabc",
    }, clock=Tick(), public_probe=probe, lifecycle_client=boom)
    assert report["mode"] == READ_ONLY and report["orders_sent"] is False and report["mainnet"] is False
    rows = {row["venue"]: row for row in report["venues"]}
    assert rows["arcus"]["status"] == TESTNET_UNAVAILABLE and rows["arcus"]["testnet_available"] is False
    assert rows["arcus"]["order_lifecycle"]["attempted"] is False
    assert rows["entropy"]["status"] == READ_ONLY_OK
    assert rows["entropy"]["testnet_endpoint"] == HYPERLIQUID_TESTNET.rest_url
    assert rows["entropy"]["credentials_present"] is True
    assert rows["entropy"]["public_latency_ms"] == 5
    assert rows["lighter"]["status"] == FAILED and rows["lighter"]["testnet_available"] is False
    assert rows["arcus"]["testnet_endpoint"] == ARCUS_TESTNET.rest_url
    assert rows["lighter"]["testnet_endpoint"] == LIGHTER_RH_TESTNET.rest_url


def test_execute_skips_missing_credentials_and_runs_one_lifecycle() -> None:
    clients: dict[str, Lifecycle] = {}

    def probe(venue: str, url: str, guard: MainnetUrlGuard) -> str:
        if venue == "arcus":
            raise TimeoutError("timed out")
        return "public ok"

    def factory(venue: str) -> Lifecycle:
        clients[venue] = Lifecycle()
        return clients[venue]

    report = verify_venues(("arcus", "entropy", "lighter"), execute=True, environ={
        "HL_TESTNET_AGENT_SK": "abc", "HL_TESTNET_ACCOUNT_ADDRESS": "0xabc",
    }, clock=Tick(), public_probe=probe, lifecycle_client=factory)
    assert report["mode"] == EXECUTE_TESTNET
    rows = {row["venue"]: row for row in report["venues"]}
    assert rows["arcus"]["status"] == TESTNET_UNAVAILABLE
    assert rows["lighter"]["status"] == SKIPPED_NO_CREDENTIALS
    assert "LIGHTER_TESTNET_API_SK" in rows["lighter"]["notes"]
    assert rows["entropy"]["status"] == PASSED
    assert clients["entropy"].calls == ["place", "query", "cancel", "query"]
    assert set(clients) == {"entropy"}
    life = rows["entropy"]["order_lifecycle"]
    assert life["place"]["ok"] is True and life["query"]["status"] == "open"
    assert life["cancel"]["confirmed_status"] == "canceled"
    assert report["orders_sent"] is True


def test_non_zero_fill_fails_and_still_cancels() -> None:
    client = Lifecycle(fill="0.1")

    def factory(_venue: str) -> Lifecycle:
        return client

    report = verify_venues(("entropy",), execute=True, environ={
        "HL_TESTNET_AGENT_SK": "abc", "HL_TESTNET_ACCOUNT_ADDRESS": "0xabc",
    }, clock=Tick(), public_probe=_ok_probe, lifecycle_client=factory)
    row = report["venues"][0]
    assert row["status"] == FAILED
    assert client.calls == ["place", "query", "cancel", "query"]
    assert row["order_lifecycle"]["query"]["filled_qty"] == "0.1"


def test_failed_place_still_attempts_cancel() -> None:
    client = Lifecycle(place_ok=False)

    report = verify_venues(("arcus",), execute=True, environ={
        "ARCUS_TESTNET_SK": "abc", "ARCUS_TESTNET_API_KEY": "def",
    }, clock=Tick(), public_probe=_ok_probe, lifecycle_client=lambda _venue: client)
    assert report["venues"][0]["status"] == FAILED
    assert client.calls == ["place", "cancel"]


_AGENT = "0x" + "11" * 20
_MASTER = "0x" + "ab" * 20


def test_info_query_uses_the_master_that_approved_the_agent() -> None:
    role = {"role": "agent", "data": {"user": _MASTER.upper()}}
    assert hyperliquid_info_user(_AGENT, _AGENT, role) == _MASTER


def test_configured_master_is_used_when_the_signer_is_not_an_agent() -> None:
    assert hyperliquid_info_user(_AGENT, _MASTER, {"role": "user"}) == _MASTER


def test_missing_master_does_not_invent_an_address() -> None:
    assert hyperliquid_info_user(_AGENT, _AGENT, None) == _AGENT
    assert hyperliquid_info_user(_AGENT, _AGENT, {"role": "agent", "data": {}}) == _AGENT
    assert hyperliquid_info_user(_AGENT, _AGENT, {"role": "agent", "data": {"user": _AGENT}}) == _AGENT


class AckLifecycle(Lifecycle):
    def place(self) -> dict[str, object]:
        self.calls.append("place")
        return {
            "ok": True, "status": "submitted", "filled_qty": "0",
            "code": 200, "tx_hash": "abc123", "message": "accepted", "client_order_index": "42",
        }

    def query(self) -> dict[str, object]:
        self.calls.append("query")
        self.queries += 1
        if self.queries == 1:
            return {"ok": True, "status": "not_found", "filled_qty": "0"}
        return {"ok": True, "status": "not_found", "filled_qty": "0"}


_LIGHTER_ENV = {"LIGHTER_TESTNET_API_SK": "abc", "LIGHTER_SIGNER_URL": "http://127.0.0.1:18080"}


def test_place_ack_fields_are_kept_on_the_lifecycle() -> None:
    client = AckLifecycle()
    report = verify_venues(("lighter",), execute=True, environ=_LIGHTER_ENV,
                           clock=Tick(), public_probe=_ok_probe, lifecycle_client=lambda _venue: client)
    place = report["venues"][0]["order_lifecycle"]["place"]
    assert place["code"] == 200
    assert place["tx_hash"] == "abc123"
    assert place["message"] == "accepted"
    assert place["client_order_index"] == "42"
    assert "tx" not in report["venues"][0]["order_lifecycle"]


def test_not_found_query_records_the_public_tx_status() -> None:
    seen: list[str] = []

    def lookup(tx_hash: str) -> dict[str, object]:
        seen.append(tx_hash)
        return summarize_lighter_tx({
            "code": 200, "status": 0, "message": "",
            "event_info": '{"ae":"invalid price"}', "info": '{"Sig":"secret"}',
        })

    client = AckLifecycle()
    report = verify_venues(("lighter",), execute=True, environ=_LIGHTER_ENV,
                           clock=Tick(), public_probe=_ok_probe, lifecycle_client=lambda _venue: client,
                           tx_lookup=lookup)
    assert seen == ["abc123"]
    tx = report["venues"][0]["order_lifecycle"]["tx"]
    assert tx["status"] == 0
    assert tx["status_name"] == "failed"
    assert tx["reason"] == "invalid price"
    assert "secret" not in render_text(report)
    assert "tx_hash=abc123" in render_text(report)
    assert "reason=invalid price" in render_text(report)


def test_resting_query_does_not_look_up_the_tx() -> None:
    def lookup(_tx_hash: str) -> dict[str, object]:
        raise AssertionError("lookup")

    client = Lifecycle()
    report = verify_venues(("lighter",), execute=True, environ=_LIGHTER_ENV,
                           clock=Tick(), public_probe=_ok_probe, lifecycle_client=lambda _venue: client,
                           tx_lookup=lookup)
    assert report["venues"][0]["status"] == PASSED
    assert "tx" not in report["venues"][0]["order_lifecycle"]
