"""Sprint 5B: Arcus Ed25519 signing vectors (self-generated throwaway keys) and mainnet hard-reject."""
from __future__ import annotations

from decimal import Decimal

import pytest
from nacl.signing import SigningKey, VerifyKey

from conftest import T0, make_registry
from trader_core.clock import FakeClock
from trader_core.exec_arcus import (ArcusExecution, arcus_scheme1_bytes, arcus_scheme2_bytes,
                                    parse_bbo_mid, parse_bbo_top, parse_book_mid_from_levels,
                                    parse_book_top_from_levels)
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


def test_cancel_open_orders_posts_each_working_order() -> None:
    import asyncio

    ad = _exec(dry=True)
    ad.dry_run = False
    calls: list[tuple[str, str]] = []

    async def fake(method: str, path: str, *, body=None, headers=None, params=None) -> dict:  # noqa: ANN001
        calls.append((method, path))
        if method == "GET":
            return {"orders": [
                {"orderId": "1", "clientId": "c1", "marketId": 7, "createdAt": 1764633600002000},
                {"orderId": "2", "clientId": "c2", "marketId": 8, "createdAt": 1764633600001000},
            ]}
        assert method == "POST" and path == "/v1/cancelOrder"
        assert isinstance(body, dict) and body["clientId"] in ("c1", "c2")
        return {"status": "ok"}

    ad._request = fake  # type: ignore[method-assign]
    result = asyncio.run(ad.cancel_open_orders())
    assert result == {"cancelled": 2, "failed": 0, "truncated": False, "seen": 2}
    assert calls == [("GET", "/v1/openOrders"), ("POST", "/v1/cancelOrder"), ("POST", "/v1/cancelOrder")]


def test_cancel_open_orders_dry_run_does_not_connect() -> None:
    import asyncio

    ad = _exec()
    with pytest.raises(RuntimeError, match="dry-run"):
        asyncio.run(ad.cancel_open_orders())
    with pytest.raises(RuntimeError, match="dry-run"):
        asyncio.run(ad.fetch_positions_body())


def test_dry_run_network_methods_do_not_connect() -> None:
    ad = _exec()
    import asyncio
    with pytest.raises(RuntimeError, match="dry-run"):
        asyncio.run(ad._request("GET", "/v1/account"))
    assert ad._session is None


def test_query_order_open_from_open_orders_and_terminal_from_history() -> None:
    """OPEN is served by /v1/openOrders; CANCELED / FILLED fall back to /v1/orders."""
    import asyncio
    import json
    from pathlib import Path

    fixtures = Path(__file__).resolve().parent / "fixtures"
    open_body = json.loads((fixtures / "arcus_open_orders_sanitized.json").read_text())
    hist_body = json.loads((fixtures / "arcus_orders_history_sanitized.json").read_text())
    ad = _exec(dry=True)
    ad.dry_run = False
    calls: list[tuple[str, dict]] = []

    async def fake_request(method: str, path: str, *, body=None, headers=None, params=None):
        calls.append((path, dict(params or {})))
        assert method == "GET"
        assert "address" in (params or {})
        assert "clientId" not in (params or {})  # official API has no clientId filter
        if path == "/v1/openOrders":
            return open_body
        if path == "/v1/orders":
            return hist_body
        raise AssertionError(path)

    ad._request = fake_request  # type: ignore[method-assign]

    open_r = asyncio.run(ad.query_order("tc-open-1"))
    assert open_r.found is not None
    assert open_r.found.status is OrderStatus.ACKED
    assert open_r.found.filled_qty == D("0")
    assert open_r.found.exchange_order_id == "ord-open-newer"
    assert calls[0][0] == "/v1/openOrders"
    assert all(c[0] != "/v1/orders" for c in calls)  # no fallback when open matches

    calls.clear()
    canceled = asyncio.run(ad.query_order("tc-canceled-1"))
    assert canceled.found is not None
    assert canceled.found.status is OrderStatus.CANCELED
    assert canceled.found.filled_qty == D("0")
    assert canceled.found.client_order_id == "tc-canceled-1"
    assert [c[0] for c in calls] == ["/v1/openOrders", "/v1/orders"]

    filled = asyncio.run(ad.query_order("tc-filled-1"))
    assert filled.found is not None
    assert filled.found.status is OrderStatus.FILLED
    assert filled.found.filled_qty == D("0.001")


def test_query_order_duplicate_client_id_picks_latest_sequence() -> None:
    import asyncio
    import json
    from pathlib import Path

    hist_body = json.loads((Path(__file__).resolve().parent / "fixtures"
                            / "arcus_orders_history_sanitized.json").read_text())
    ad = _exec(dry=True)
    ad.dry_run = False

    async def fake_request(method: str, path: str, *, body=None, headers=None, params=None):
        if path == "/v1/openOrders":
            return {"orders": [], "total": 0}
        if path == "/v1/orders":
            return hist_body
        raise AssertionError(path)

    ad._request = fake_request  # type: ignore[method-assign]
    r = asyncio.run(ad.query_order("tc-dup-1"))
    assert r.found is not None
    assert r.found.exchange_order_id == "ord-dup-latest"
    assert r.found.status is OrderStatus.CANCELED


def test_query_order_not_found_returns_none() -> None:
    import asyncio
    ad = _exec(dry=True)
    ad.dry_run = False

    async def fake_request(method: str, path: str, *, body=None, headers=None, params=None):
        return {"orders": [], "total": 0}

    ad._request = fake_request  # type: ignore[method-assign]
    r = asyncio.run(ad.query_order("tc-missing"))
    assert r.found is None


def test_query_order_pages_history_until_match() -> None:
    import asyncio
    ad = _exec(dry=True)
    ad.dry_run = False
    pages: list[dict] = []
    from trader_core.exec_arcus import ARCUS_ORDERS_PAGE_LIMIT

    page0 = {
        "orders": [{
            "orderId": f"ord-page0-{i}", "clientId": f"other-{i}", "status": "CANCELED",
            "price": "1", "originalSize": "1", "filledSize": "0", "remainingSize": "1",
            "marketId": 1, "marketDisplayName": "BTC-USD", "side": "BUY",
            "updatedAt": 1764633600000000 - i, "createdAt": 1764633600000000 - i,
            "sequenceNumber": 1000 - i,
        } for i in range(ARCUS_ORDERS_PAGE_LIMIT)],
        "total": ARCUS_ORDERS_PAGE_LIMIT,
    }
    page1 = {
        "orders": [{
            "orderId": "ord-match", "clientId": "tc-paged", "status": "FILLED",
            "price": "1", "originalSize": "0.002", "filledSize": "0.002", "remainingSize": "0",
            "marketId": 1, "marketDisplayName": "BTC-USD", "side": "BUY",
            "updatedAt": 1764633500000000, "createdAt": 1764633500000000,
            "sequenceNumber": 50,
        }],
        "total": 1,
    }

    async def fake_request(method: str, path: str, *, body=None, headers=None, params=None):
        params = dict(params or {})
        if path == "/v1/openOrders":
            return {"orders": [], "total": 0}
        if path == "/v1/orders":
            pages.append(params)
            if "to" not in params:
                return page0
            return page1
        raise AssertionError(path)

    ad._request = fake_request  # type: ignore[method-assign]
    r = asyncio.run(ad.query_order("tc-paged"))
    assert r.found is not None and r.found.status is OrderStatus.FILLED
    assert r.found.filled_qty == D("0.002")
    assert len(pages) == 2
    assert "to" in pages[1]
    assert int(pages[1]["to"]) == 1764633600000000 - (ARCUS_ORDERS_PAGE_LIMIT - 1)



def test_parse_bbo_and_book_levels_expose_tops_and_mid() -> None:
    bbo = {"bestBid": {"price": "59990.1", "size": "1"}, "bestAsk": {"price": "60010.2", "size": "2"}}
    bid, ask = parse_bbo_top(bbo)
    assert bid == D("59990.1") and ask == D("60010.2")
    assert parse_bbo_mid(bbo) == (bid + ask) / 2
    contents = {"bids": [["59991.0", "0.5"]], "asks": [["60009.0", "0.4"]]}
    top = parse_book_top_from_levels(contents)
    assert top == (D("59991.0"), D("60009.0"))
    assert parse_book_mid_from_levels(contents) == D("60000.0")


def test_query_fills_dry_run_opens_no_socket() -> None:
    """Sprint 6A: GET /v1/fills helper is a no-op in dry-run (no network)."""
    import asyncio
    k = SigningKey.generate()
    ad = ArcusExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                        secret_hex=bytes(k).hex(), api_key_hex=bytes(k.verify_key).hex(),
                        address="0x" + "11" * 20, account_index=0, dry_run=True)
    assert asyncio.run(ad.query_fills(market="BTC-USD")) == ()


def test_sprint6c_mainnet_adapter_only_with_mainnet_guard_and_profile_urls() -> None:
    from trader_core.exec_base import ARCUS_MAINNET, EnvironmentViolation
    sk, pub = _throwaway()
    kw = dict(secret_hex=sk, api_key_hex=pub, address="0x" + "ab" * 20, account_index=0, dry_run=True)
    assert _exec().environment == "testnet"                                   # default unchanged
    g = EnvironmentGuard("mainnet")
    ad = ArcusExecution(g, FakeClock(T0), make_registry(), rest_url=ARCUS_MAINNET.rest_url,
                        ws_url=ARCUS_MAINNET.ws_url, **kw)
    assert ad.environment == "mainnet"
    g.check_adapter(ad, (ad.rest_url, ad.ws_url))
    with pytest.raises(EnvironmentViolation):                                 # mainnet guard refuses testnet defaults
        ArcusExecution(g, FakeClock(T0), make_registry(), **kw)
    with pytest.raises(EnvironmentViolation):                                 # testnet guard refuses mainnet URLs
        ArcusExecution(EnvironmentGuard(), FakeClock(T0), make_registry(), rest_url=ARCUS_MAINNET.rest_url,
                       ws_url=ARCUS_MAINNET.ws_url, **kw)
