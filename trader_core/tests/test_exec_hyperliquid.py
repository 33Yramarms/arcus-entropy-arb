"""Sprint 5B: Hyperliquid EIP-712 signing (self-generated throwaway keys) and mainnet hard-reject."""
from __future__ import annotations

from decimal import Decimal

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

from trader_core.clock import FakeClock
from trader_core.exec_base import EnvironmentGuard, EnvironmentViolation
from trader_core.exec_hyperliquid import (ZERO_ADDRESS, HyperliquidExecution, action_hash,
                                          sign_l1_action)
from trader_core.models import Side, VenueId
from trader_core.oms import LegRole, OrderRequest, OrderSnapshot, OrderStatus, OrderType, TimeInForce, make_client_order_id

D = Decimal
T0 = 1_800_000_000_000


def _throwaway():
    # SELF-GENERATED throwaway secp256k1 key, created at test time, never committed.
    # No official published HL L1 test vector is cited here; we check recover(signer) == agent address.
    acct = Account.create()
    return acct.key.hex(), acct.address


def _order(px="60000", qty="0.001") -> OrderSnapshot:
    req = OrderRequest("i", "g", LegRole.PRIMARY, 0, 0, VenueId.HYPERLIQUID, "BTC", "BTC", Side.BUY,
                       D(qty), D(px), OrderType.LIMIT, TimeInForce.IOC, "r")
    cid = make_client_order_id(req)
    return OrderSnapshot(cid, req, OrderStatus.RESERVED, D(0), D(0), D(0), T0, T0)


def _exec(sk: str, addr: str) -> HyperliquidExecution:
    return HyperliquidExecution(EnvironmentGuard("testnet"), FakeClock(T0), secret_hex=sk,
                                account_address=addr, asset_index={"BTC": 0}, sz_decimals={"BTC": 5},
                                dry_run=True)


def test_l1_signature_recovers_the_throwaway_agent() -> None:
    sk, addr = _throwaway()
    action = {"type": "scheduleCancel", "time": T0 + 10_000}
    sig = sign_l1_action(sk, action, T0, is_mainnet=False)
    digest = action_hash(action, T0)
    typed = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"},
            ],
            "Agent": [{"name": "source", "type": "string"}, {"name": "connectionId", "type": "bytes32"}],
        },
        "primaryType": "Agent",
        "domain": {"name": "Exchange", "version": "1", "chainId": 1337, "verifyingContract": ZERO_ADDRESS},
        "message": {"source": "b", "connectionId": digest},
    }
    recovered = Account.recover_message(encode_typed_data(full_message=typed),
                                        signature=bytes.fromhex(sig["r"][2:]) + bytes.fromhex(sig["s"][2:]) + bytes([sig["v"]]))
    assert recovered.lower() == addr.lower()


def test_is_mainnet_signing_is_refused() -> None:
    sk, _ = _throwaway()
    with pytest.raises(Exception, match="mainnet"):
        sign_l1_action(sk, {"type": "scheduleCancel"}, T0, is_mainnet=True)


def test_order_action_uses_five_sig_fig_formatter_and_signs() -> None:
    sk, addr = _throwaway()
    ad = _exec(sk, addr)
    env = ad.sign_action(ad.order_action(_order()), nonce=T0)
    assert env["action"]["type"] == "order"
    assert env["action"]["orders"][0]["p"]  # wire string, trailing zeros stripped
    assert env["action"]["orders"][0]["t"]["limit"]["tif"] == "Ioc"
    assert ad.signed[0]["recovered"] == ad.agent_address


def test_constructor_refuses_mainnet_host() -> None:
    sk, addr = _throwaway()
    with pytest.raises(EnvironmentViolation, match="MAINNET"):
        HyperliquidExecution(EnvironmentGuard("testnet"), FakeClock(T0), secret_hex=sk,
                             account_address=addr, rest_url="https://api.hyperliquid.xyz", dry_run=True)
