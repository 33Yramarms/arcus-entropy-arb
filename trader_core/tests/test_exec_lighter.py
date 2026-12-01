"""Sprint 5B: Lighter injectable signer, OMS nonce / client_order_index wiring, official stub, mainnet reject."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from conftest import T0, make_registry
from trader_core.clock import FakeClock
from trader_core.exec_base import EnvironmentGuard, EnvironmentViolation
from trader_core.exec_lighter import (TESTNET_CHAIN_ID, TX_L2_CANCEL_ALL_ORDERS, TX_L2_CREATE_ORDER,
                                      LighterExecution, OfficialLighterSigner, OfficialSignerNotAvailable,
                                      RecordingSigner)
from trader_core.models import Side, VenueId
from trader_core.oms import (LIGHTER_MAX_NONCE, LegRole, OrderRequest, OrderSnapshot, OrderStatus,
                             OrderType, TimeInForce, make_client_order_id)

D = Decimal


def _order(*, nonce=1, coi=1, tif=TimeInForce.IOC) -> OrderSnapshot:
    req = OrderRequest("i", "g", LegRole.PRIMARY, 0, 0, VenueId.LIGHTER, "BTC", "BTC", Side.SELL,
                       D("0.001"), D("60000.0"), OrderType.LIMIT, tif, "r", expiry_ms=T0 + 600_000)
    cid = make_client_order_id(req)
    return OrderSnapshot(cid, req, OrderStatus.RESERVED, D(0), D(0), D(0), T0, T0,
                         client_order_index=coi, nonce=nonce)


def _exec(signer=None, **kw) -> LighterExecution:
    return LighterExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                            signer=signer or RecordingSigner(), account_index=3, api_key_index=4,
                            dms_key_index=5, dry_run=True, **kw)


def test_official_signer_stub_raises_without_loading_a_binary() -> None:
    stub = OfficialLighterSigner()
    with pytest.raises(OfficialSignerNotAvailable, match="not bundled"):
        stub.sign_create_order()


def test_create_order_wires_oms_nonce_and_client_order_index() -> None:
    rec = RecordingSigner()
    ad = _exec(rec)
    packed = ad.sign_create(_order(nonce=7, coi=42))
    assert packed["txType"] == TX_L2_CREATE_ORDER and packed["nonce"] == 7
    name, args = rec.calls[-1]
    assert name == "sign_create_order"
    assert args["nonce"] == 7 and args["client_order_index"] == 42
    assert args["api_key_index"] == 4 and args["account_index"] == 3
    assert args["is_ask"] == 1 and args["time_in_force"] == 0   # IOC


def test_client_order_index_cap_and_missing_nonce_refused() -> None:
    ad = _exec()
    with pytest.raises(Exception, match="client_order_index"):
        ad.sign_create(_order(coi=LIGHTER_MAX_NONCE + 1))
    req = _order().request
    cid = make_client_order_id(req)
    bare = OrderSnapshot(cid, req, OrderStatus.RESERVED, D(0), D(0), D(0), T0, T0)
    with pytest.raises(Exception, match="nonce"):
        ad.sign_create(bare)


def test_schedule_cancel_uses_the_dms_key_slot() -> None:
    rec = RecordingSigner()
    ad = _exec(rec)
    packed = ad.sign_schedule_cancel(T0 + 360_000, nonce=9)
    assert packed["txType"] == TX_L2_CANCEL_ALL_ORDERS
    assert packed["api_key_index"] == 5 and packed["timeInForce"] == 1
    assert rec.calls[-1][1]["api_key_index"] == 5
    abort = ad.sign_schedule_cancel(None, nonce=10)
    assert abort["timeInForce"] == 2


def test_same_dms_and_order_key_refused_and_mainnet_host_refused() -> None:
    with pytest.raises(ValueError, match="71003"):
        LighterExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                         signer=RecordingSigner(), account_index=0, api_key_index=4, dms_key_index=4,
                         dry_run=True)
    with pytest.raises(EnvironmentViolation, match="MAINNET|not a documented"):
        LighterExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                         signer=RecordingSigner(), account_index=0, api_key_index=4, dms_key_index=5,
                         rest_url="https://mainnet.zklighter.elliot.ai", dry_run=True)
    with pytest.raises(EnvironmentViolation, match="MAINNET"):
        EnvironmentGuard("testnet").check_chain_id(VenueId.LIGHTER, 304)
    EnvironmentGuard("testnet").check_chain_id(VenueId.LIGHTER, TESTNET_CHAIN_ID)


def test_default_urls_are_rh_testnet_and_reserved_indexes_refused() -> None:
    from trader_core.exec_lighter import TESTNET_REST, TESTNET_WS
    assert TESTNET_REST == "https://api.rh-testnet.lighter.xyz"
    assert TESTNET_WS == "wss://api.rh-testnet.lighter.xyz/stream"
    ad = _exec()
    assert ad.rest_url == TESTNET_REST and ad.chain_id == TESTNET_CHAIN_ID
    with pytest.raises(EnvironmentViolation, match="usable Lighter API key index"):
        LighterExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                         signer=RecordingSigner(), account_index=0, api_key_index=0, dms_key_index=5,
                         dry_run=True)
    with pytest.raises(EnvironmentViolation, match="157"):
        LighterExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                         signer=RecordingSigner(), account_index=0, api_key_index=4, dms_key_index=157,
                         dry_run=True)
    with pytest.raises(EnvironmentViolation, match="single documented deployment profile"):
        LighterExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                         signer=RecordingSigner(), account_index=0, api_key_index=4, dms_key_index=5,
                         rest_url="https://api.rh-testnet.lighter.xyz",
                         ws_url="wss://api.testnet.lighter.xyz/stream", dry_run=True)


def test_query_order_matches_active_then_inactive() -> None:
    ad = _exec()
    # dry_run short-circuits; monkeypatch _get on a live-flagged instance that never opens a socket
    ad.dry_run = False

    async def fake_get(path: str, params: dict[str, str], *, headers: dict[str, str] | None = None):
        if path.endswith("/nextNonce"):
            return {"next_nonce": 11}
        if path.endswith("/accountActiveOrders"):
            return {"code": 200, "orders": []}
        if path.endswith("/accountInactiveOrders"):
            return {"code": 200, "orders": [{
                "order_index": 9, "client_order_index": 42, "order_id": "ord-9",
                "client_order_id": "42", "initial_base_amount": "0.001",
                "remaining_base_amount": "0", "filled_base_amount": "0.001",
                "price": "60000.0", "status": "filled",
            }]}
        raise AssertionError(path)

    ad._get = fake_get  # type: ignore[method-assign]
    rec = ad.signer
    result = asyncio.run(ad.query_order("42"))
    assert result.next_nonce == 11
    assert result.found is not None
    assert result.found.status.name == "FILLED"
    assert result.found.filled_qty == D("0.001")
    assert result.found.exchange_order_id == "ord-9"
    # create_auth_token was used for the private order queries
    assert any(c[0] == "create_auth_token" for c in rec.calls)


def test_query_positions_and_balances_parse_account_body() -> None:
    ad = _exec()
    ad.dry_run = False

    async def fake_get(path: str, params: dict[str, str], *, headers: dict[str, str] | None = None):
        assert path.endswith("/account") and params["by"] == "index"
        return {
            "code": 200, "total": 1, "next_cursor": "",
            "accounts": [{
                "available_balance": "100.5", "collateral": "120.0",
                "assets": [{"symbol": "USDC", "asset_id": 0, "balance": "120.0",
                            "locked_balance": "19.5", "margin_balance": "0", "margin_mode": "0",
                            "multiplier": "1"}],
                "positions": [{"market_id": 4096, "symbol": "BTC", "sign": -1, "position": "0.002",
                               "avg_entry_price": "60400.0", "initial_margin_fraction": "0",
                               "open_order_count": 0, "pending_order_count": 0,
                               "position_tied_order_count": 0, "position_value": "0",
                               "unrealized_pnl": "0", "realized_pnl": "0", "liquidation_price": "0",
                               "margin_mode": 0, "margin_set_flag": 0, "allocated_margin": "0",
                               "total_discount": "0"}],
            }],
        }

    ad._get = fake_get  # type: ignore[method-assign]
    poss = asyncio.run(ad.query_positions())
    bals = asyncio.run(ad.query_balances())
    assert len(poss) == 1 and poss[0].native_symbol == "BTC" and poss[0].qty == D("-0.002")
    assert poss[0].entry_price == D("60400.0")
    assert bals[0].asset == "USDC" and bals[0].total == D("120.0") and bals[0].available == D("100.5")


def test_local_http_signer_rejects_non_loopback_and_talks_to_mock() -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import json
    import threading
    from trader_core.exec_base import EnvironmentViolation
    from trader_core.exec_lighter import LocalHttpLighterSigner, assert_loopback_signer_target

    with pytest.raises(EnvironmentViolation, match="127.0.0.1"):
        assert_loopback_signer_target("http://8.8.8.8:18080")
    with pytest.raises(EnvironmentViolation, match="127.0.0.1"):
        LocalHttpLighterSigner("http://localhost:18080")
    with pytest.raises(EnvironmentViolation):
        LocalHttpLighterSigner("https://127.0.0.1:18080")
    with pytest.raises(EnvironmentViolation):
        LocalHttpLighterSigner("unix://relative.sock")

    got: dict = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            got["path"] = self.path
            got["body"] = json.loads(self.rfile.read(n))
            payload = {"txInfo": "{\"ok\":true}", "authToken": "tok"} 
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args: object) -> None:  # silence
            return

    httpd = HTTPServer(("127.0.0.1", 0), H)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        sig = LocalHttpLighterSigner(f"http://127.0.0.1:{port}")
        assert sig.sign_create_order(market_index=4096, nonce=1) == '{"ok":true}'
        assert got["path"] == "/v1/sign/create-order"
        assert got["body"]["market_index"] == 4096
        assert sig.create_auth_token(deadline_unix=1, api_key_index=4, account_index=0) == "tok"
    finally:
        httpd.shutdown()


def test_query_order_parses_official_nextNonce_field() -> None:
    ad = _exec()
    ad.dry_run = False

    async def fake_get(path: str, params: dict[str, str], *, headers: dict[str, str] | None = None):
        if path.endswith("/nextNonce"):
            assert params["account_index"] == "3" and params["api_key_index"] == "4"
            return {"code": 200, "nonce": 11}  # official field name
        if path.endswith("/accountActiveOrders"):
            return {"code": 200, "orders": []}
        if path.endswith("/accountInactiveOrders"):
            return {"code": 200, "orders": [{
                "order_index": 9, "client_order_index": 42, "order_id": "ord-9",
                "client_order_id": "42", "initial_base_amount": "0.001",
                "remaining_base_amount": "0", "filled_base_amount": "0.001",
                "price": "60000.0", "status": "filled",
            }]}
        raise AssertionError(path)

    ad._get = fake_get  # type: ignore[method-assign]
    result = asyncio.run(ad.query_order("42"))
    assert result.next_nonce == 11


def _patch_guard(ad: LighterExecution, monkeypatch: pytest.MonkeyPatch, rest_url: str) -> LighterExecution:
    ad.dry_run = False
    ad.rest_url = rest_url.rstrip("/")
    monkeypatch.setattr(ad.guard, "check_endpoint", lambda *a, **k: None)
    monkeypatch.setattr(ad.guard, "check_chain_id", lambda *a, **k: None)
    return ad


async def _start_app(app: object) -> tuple[str, object]:
    from aiohttp import web
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return f"http://127.0.0.1:{port}", runner


def test_send_tx_is_form_urlencoded_and_nonce_slots_are_independent(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Live sendTx uses form fields tx_type/tx_info (not JSON txType/txInfo).

    Trade slot 4 and DMS slot 5 fetch and increment nextNonce independently.
    """
    from aiohttp import web
    from trader_core.exec_lighter import TX_L2_CANCEL_ALL_ORDERS, TX_L2_CANCEL_ORDER, TX_L2_CREATE_ORDER

    posts: list[dict[str, str]] = []
    next_calls: list[dict[str, str]] = []
    slot_next = {"4": 20, "5": 3}

    async def sendtx(request: web.Request) -> web.Response:
        assert request.content_type.startswith("application/x-www-form-urlencoded")
        raw = (await request.read()).decode()
        assert "txType=" not in raw and "tx_info=" in raw and "tx_type=" in raw
        data = {k: v for k, v in (p.split("=", 1) for p in raw.split("&") if p)}
        from urllib.parse import unquote_plus
        data = {unquote_plus(k): unquote_plus(v) for k, v in data.items()}
        posts.append(data)
        return web.json_response({"code": 200, "tx_hash": "0xabc", "predicted_execution_time_ms": 1})

    async def nextnonce(request: web.Request) -> web.Response:
        params = dict(request.query)
        next_calls.append(params)
        idx = params["api_key_index"]
        return web.json_response({"code": 200, "nonce": slot_next[idx]})

    app = web.Application()
    app.router.add_post("/api/v1/sendTx", sendtx)
    app.router.add_get("/api/v1/nextNonce", nextnonce)

    async def go() -> None:
        url, runner = await _start_app(app)
        ad = _patch_guard(_exec(), monkeypatch, url)
        try:
            o1 = _order(nonce=None, coi=1)
            await ad.submit_order(o1)
            assert o1.nonce == 20  # venue SoT overwrites missing/stale OMS hint
            await ad.cancel_order(o1)
            assert o1.cancel_nonce == 21
            await ad.set_dead_man_switch(T0 + 360_000)
            # second trade tx after cancel must not bump the DMS slot
            o2 = _order(nonce=99, coi=2)  # stale OMS preferred 99 != venue 22
            await ad.submit_order(o2)
            assert o2.nonce == 22
        finally:
            await ad.aclose()
            await runner.cleanup()

    asyncio.run(go())
    assert [c["api_key_index"] for c in next_calls] == ["4", "5"]
    assert [c["account_index"] for c in next_calls] == ["3", "3"]
    assert [p["tx_type"] for p in posts] == [
        str(TX_L2_CREATE_ORDER), str(TX_L2_CANCEL_ORDER),
        str(TX_L2_CANCEL_ALL_ORDERS), str(TX_L2_CREATE_ORDER),
    ]
    assert all("tx_info" in p and "txType" not in p and "txInfo" not in p for p in posts)
    assert "price_protection" not in posts[0]  # official default true when omitted


def test_nonce_cache_invalidates_on_nonce_error_and_network_not_on_20001(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from aiohttp import web
    from trader_core.exec_base import BusinessRejectError, RetryableNetworkError

    next_calls: list[str] = []
    send_n = {"n": 0}

    async def sendtx(request: web.Request) -> web.Response:
        send_n["n"] += 1
        n = send_n["n"]
        await request.read()
        if n == 1:
            return web.json_response({"code": 20001, "message": "invalid param "})
        if n == 2:
            return web.json_response({"code": 21104, "message": "invalid nonce"})
        if n == 3:
            raise web.HTTPGatewayTimeout()
        return web.json_response({"code": 200, "tx_hash": "0xok", "predicted_execution_time_ms": 1})

    async def nextnonce(request: web.Request) -> web.Response:
        next_calls.append(str(request.query["api_key_index"]))
        return web.json_response({"code": 200, "nonce": 40})

    app = web.Application()
    app.router.add_post("/api/v1/sendTx", sendtx)
    app.router.add_get("/api/v1/nextNonce", nextnonce)

    async def go() -> None:
        url, runner = await _start_app(app)
        ad = _patch_guard(_exec(), monkeypatch, url)
        try:
            o = _order(nonce=None, coi=1)
            with pytest.raises(BusinessRejectError, match="invalid param"):
                await ad.submit_order(o)
            assert ad._nonce_next[4] == 40  # unused nonce kept (20001 does not consume or refetch)
            with pytest.raises(BusinessRejectError, match="invalid nonce"):
                await ad.submit_order(o)
            assert 4 not in ad._nonce_next  # nonce-class invalidates
            with pytest.raises((RetryableNetworkError, BusinessRejectError, Exception)):
                await ad.submit_order(o)
            assert 4 not in ad._nonce_next
            await ad.submit_order(o)
            assert o.nonce == 40
            assert ad._nonce_next[4] == 41
        finally:
            await ad.aclose()
            await runner.cleanup()

    asyncio.run(go())
    # fetch, (20001 no refetch), (21104 invalidate), refetch on next, (timeout invalidate), refetch, success
    assert next_calls == ["4", "4", "4"]


def test_submit_then_cancel_reuses_one_session_without_loop_warnings(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """One asyncio.run: submit_order then cancel_order reuse the same ClientSession.

    No 'Event loop is closed' and no 'Unclosed client session' / ResourceWarning.
    """
    import gc
    import warnings
    from aiohttp import web

    sessions: list[int] = []

    async def sendtx(request: web.Request) -> web.Response:
        await request.read()
        return web.json_response({"code": 200, "tx_hash": "0x1", "predicted_execution_time_ms": 1})

    async def nextnonce(request: web.Request) -> web.Response:
        return web.json_response({"code": 200, "nonce": 5})

    app = web.Application()
    app.router.add_post("/api/v1/sendTx", sendtx)
    app.router.add_get("/api/v1/nextNonce", nextnonce)

    async def go() -> None:
        url, runner = await _start_app(app)
        ad = _patch_guard(_exec(), monkeypatch, url)
        try:
            o = _order(nonce=None, coi=7)
            await ad.submit_order(o)
            sessions.append(id(ad._session))
            await ad.cancel_order(o)
            sessions.append(id(ad._session))
        finally:
            await ad.aclose()
            await runner.cleanup()
            assert ad._session is None

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(go())
        gc.collect()
    assert sessions[0] == sessions[1] and sessions[0] != 0
    texts = [str(w.message) for w in caught]
    assert not any("Event loop is closed" in s for s in texts)
    assert not any("Unclosed client session" in s for s in texts)
    assert not any(issubclass(w.category, ResourceWarning) and "session" in str(w.message).lower()
                   for w in caught)


def test_dry_run_nonce_uses_local_counters_and_does_not_fetch() -> None:
    rec = RecordingSigner()
    ad = _exec(rec)

    async def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise AssertionError("dry-run must not call the network")

    ad._get = boom  # type: ignore[method-assign]
    ad._send_tx = boom  # type: ignore[method-assign]

    async def go() -> None:
        o = _order(nonce=7, coi=42)
        await ad.submit_order(o)
        assert o.nonce == 7
        await ad.cancel_order(o)
        assert o.cancel_nonce == 8  # local trade-slot cursor advanced
        ack = await ad.set_dead_man_switch(T0 + 360_000)
        assert ack.deadline_ms == T0 + 360_000
        # DMS slot starts at 0 and is independent of the trade slot
        assert rec.calls[-1][1]["nonce"] == 0
        assert rec.calls[-1][1]["api_key_index"] == 5

    asyncio.run(go())
    assert ad._nonce_next[4] == 9
    assert ad._nonce_next[5] == 1
