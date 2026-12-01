"""Sprint 5B: Arcus Ed25519 signing vectors (self-generated throwaway keys) and mainnet hard-reject."""
from __future__ import annotations

from decimal import Decimal

import pytest
from nacl.signing import SigningKey, VerifyKey

from conftest import T0, make_registry
from trader_core.clock import FakeClock
from trader_core.exec_arcus import ArcusExecution, arcus_scheme1_bytes, arcus_scheme2_bytes
from trader_core.exec_base import EnvironmentGuard, EnvironmentViolation
from trader_core.models import Side, VenueId
from trader_core.oms import LegRole, OrderRequest, OrderSnapshot, OrderStatus, OrderType, TimeInForce, make_client_order_id

D = Decimal


def _throwaway() -> tuple[str, str]:
    # SELF-GENERATED throwaway key, created at test time, never committed.
    sk = SigningKey.generate()
    return bytes(sk).hex(), bytes(sk.verify_key).hex()


def _order(reg, sk_clock=T0) -> OrderSnapshot:
    req = OrderRequest("i", "g", LegRole.PRIMARY, 0, 0, VenueId.ARCUS, "BTC", "BTC-USD", Side.BUY,
                       D("0.001"), D("60000.0"), OrderType.LIMIT, TimeInForce.POST_ONLY, "r",
                       expiry_ms=sk_clock + 40 * 86_400_000)
    cid = make_client_order_id(req)
    return OrderSnapshot(cid, req, OrderStatus.RESERVED, D(0), D(0), D(0), sk_clock, sk_clock)


def _exec(dry: bool = True) -> ArcusExecution:
    sk, pub = _throwaway()
    return ArcusExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                          secret_hex=sk, api_key_hex=pub, address="0x" + "ab" * 20,
                          account_index=0, dry_run=dry)


def test_scheme1_signature_verifies_with_the_throwaway_key() -> None:
    """Self-generated throwaway vector (no official published Ed25519 vector for Arcus compact payloads)."""
    ad = _exec()
    order = _order(ad.registry)
    body, ts, sig = ad.sign_place(order, ts_ns=T0 * 1_000_000)
    payload = ad.place_payload(order, T0 * 1_000_000)
    raw = arcus_scheme1_bytes(payload)
    VerifyKey(bytes.fromhex(ad._api_key)).verify(raw, bytes.fromhex(sig))
    assert body["clientId"] == order.client_order_id
    assert body["timeInForce"] == "ALO"
    assert payload["ad"] == ad.address and payload["ad"] == payload["ad"].lower()
    assert payload["op"] == 1 and payload["v"] == 1
    assert "signature" not in str(ad.signed)


def test_scheme2_schedule_cancel_signs_timestamp_plus_action_plus_body() -> None:
    ad = _exec()
    body, ts, sig = ad.sign_schedule_cancel(T0 + 60_000, ts_ns=T0 * 1_000_000)
    raw = arcus_scheme2_bytes(ts, "scheduleCancel", body)
    VerifyKey(bytes.fromhex(ad._api_key)).verify(raw, bytes.fromhex(sig))
    assert body["time"] == (T0 + 60_000) * 1000          # official microseconds
    disarm, ts2, sig2 = ad.sign_schedule_cancel(None, ts_ns=T0 * 1_000_000)
    assert "time" not in disarm
    VerifyKey(bytes.fromhex(ad._api_key)).verify(arcus_scheme2_bytes(ts2, "scheduleCancel", disarm),
                                                 bytes.fromhex(sig2))


def test_constructor_and_submit_refuse_mainnet() -> None:
    sk, pub = _throwaway()
    guard = EnvironmentGuard("testnet")
    with pytest.raises(EnvironmentViolation, match="MAINNET"):
        ArcusExecution(guard, FakeClock(T0), make_registry(), secret_hex=sk, api_key_hex=pub,
                       address="0x" + "ab" * 20, account_index=0, rest_url="https://api.arcus.xyz",
                       dry_run=True)
    ad = _exec()
    import asyncio
    asyncio.run(ad.submit_order(_order(ad.registry)))  # dry-run: signs, no net
    assert ad.signed


def test_dry_run_network_methods_do_not_connect() -> None:
    ad = _exec()
    import asyncio
    with pytest.raises(RuntimeError, match="dry-run"):
        asyncio.run(ad._request("GET", "/v1/account"))
    assert ad._session is None
