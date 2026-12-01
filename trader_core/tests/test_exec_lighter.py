"""Sprint 5B: Lighter injectable signer, OMS nonce / client_order_index wiring, official stub, mainnet reject."""
from __future__ import annotations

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
                            signer=signer or RecordingSigner(), account_index=3, api_key_index=2,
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
    assert args["api_key_index"] == 2 and args["account_index"] == 3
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
                         signer=RecordingSigner(), account_index=0, api_key_index=1, dms_key_index=1,
                         dry_run=True)
    with pytest.raises(EnvironmentViolation, match="MAINNET|not a documented"):
        LighterExecution(EnvironmentGuard("testnet"), FakeClock(T0), make_registry(),
                         signer=RecordingSigner(), account_index=0, api_key_index=1, dms_key_index=2,
                         rest_url="https://mainnet.zklighter.elliot.ai", dry_run=True)
    with pytest.raises(EnvironmentViolation, match="MAINNET"):
        EnvironmentGuard("testnet").check_chain_id(VenueId.LIGHTER, 304)
    EnvironmentGuard("testnet").check_chain_id(VenueId.LIGHTER, TESTNET_CHAIN_ID)
