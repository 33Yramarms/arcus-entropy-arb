"""Sans-I/O parsers for official Lighter REST bodies (Sprint 5C)."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from trader_core.lighter_rest import (LIGHTER_COLLATERAL_ASSET, LIGHTER_TRADE_FEE_RATE_DIVISOR,
                                      find_order, is_dms_canceled_unfilled, map_order_status,
                                      our_trade_is_maker, trade_fee_usd,
                                      market_spec_for_symbol, mid_from_top, parse_balances, parse_next_nonce,
                                      parse_order_book_details, parse_order_book_top, parse_orders,
                                      parse_positions, parse_trades, trade_fee_scale_candidates)
from trader_core.oms import OrderStatus, VenueOrderState

D = Decimal
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_order_book_details_fixture_yields_rh_testnet_market_ids() -> None:
    body = json.loads((FIXTURES / "lighter_rh_testnet_orderBookDetails_sanitized.json").read_text())
    specs = parse_order_book_details(body)
    btc = market_spec_for_symbol(specs, "BTC")
    assert btc.market_id == 4096 and btc.size_decimals == 5 and btc.price_decimals == 1
    assert btc.mark_price == D("60464.9")
    assert btc.min_quote_amount == D("10.000000")
    eth = market_spec_for_symbol(specs, "ETH")
    assert eth.market_id == 4095


def test_order_book_top_mid_from_sanitized_fixture() -> None:
    body = json.loads((FIXTURES / "lighter_rh_testnet_orderBookOrders_sanitized.json").read_text())
    bid, ask = parse_order_book_top(body)
    assert bid == D("60400.0") and ask == D("60500.0")
    assert mid_from_top(bid, ask) == D("60450.0")


def test_positions_sign_and_balances_from_assets() -> None:
    body = {"code": 200, "total": 1, "next_cursor": "", "accounts": [{
        "available_balance": "80", "collateral": "100",
        "assets": [{"symbol": "USDC", "balance": "100", "locked_balance": "20"}],
        "positions": [{"symbol": "ETH", "sign": 1, "position": "0.50", "avg_entry_price": "1600.00"}],
    }]}
    poss = parse_positions(body)
    bals = parse_balances(body)
    assert poss[0]["qty"] == D("0.50") and poss[0]["entry_price"] == D("1600.00")
    assert bals[0]["asset"] == "USDC" and bals[0]["available"] == D("80")


def test_position_sign_refused_if_not_unit() -> None:
    body = {"accounts": [{"positions": [{"symbol": "ETH", "sign": 2, "position": "1"}]}]}
    with pytest.raises(ValueError, match="sign"):
        parse_positions(body)


def test_balances_fallback_label_when_assets_missing() -> None:
    body = {"accounts": [{"available_balance": "7", "collateral": "9"}]}
    bals = parse_balances(body)
    assert bals[0]["asset"] == LIGHTER_COLLATERAL_ASSET == "USDC"
    assert bals[0]["total"] == D("9") and bals[0]["available"] == D("7")


def test_find_order_and_status_mapping() -> None:
    body = {"code": 200, "orders": [
        {"client_order_index": 7, "client_order_id": "cid-7", "order_id": "oid-7",
         "filled_base_amount": "0", "status": "open"},
        {"client_order_index": 8, "order_id": "oid-8", "filled_base_amount": "0.2",
         "initial_base_amount": "1", "remaining_base_amount": "0.8", "status": "open"},
        {"client_order_index": 9, "order_id": "oid-9", "filled_base_amount": "1", "status": "canceled-expired"},
    ]}
    open_ = find_order(body, "cid-7")
    assert open_ is not None and open_.status is OrderStatus.ACKED
    part = find_order(body, "8")
    assert part is not None and part.status is OrderStatus.PARTIALLY_FILLED and part.filled_qty == D("0.2")
    exp = find_order(body, "9")
    assert exp is not None and exp.status is OrderStatus.EXPIRED
    assert find_order(body, "missing") is None
    assert map_order_status("canceled-self-trade", D(0)) is OrderStatus.CANCELED
    assert map_order_status("mystery", D(0)) is OrderStatus.UNKNOWN_RECONCILING
    assert len(parse_orders(body)) == 3


def test_parse_trades_size_price_are_decimals_and_fee_uses_maker_rate() -> None:
    body = {"code": 200, "trades": [{
        "trade_id": 1, "trade_id_str": "1", "size": "0.001", "price": "60464.9",
        "usd_amount": "60.4649",
        "ask_account_id": 3, "bid_account_id": 9, "is_maker_ask": True,
        "ask_client_id": 42, "ask_client_id_str": "42", "timestamp": 1000,
        "taker_fee": 50, "maker_fee": 10,
    }]}
    fills = parse_trades(body, account_index=3)
    assert len(fills) == 1
    assert fills[0].qty == D("0.001") and fills[0].price == D("60464.9")
    # we are the ask and is_maker_ask=True → maker_fee=10, not taker_fee=50
    assert fills[0].fee_usd == D("60.4649") * D(10) / D(1_000_000)
    assert fills[0].liquidity == "maker" and fills[0].client_order_id == "42"
    # the bid account on the same print is the taker
    taker = parse_trades(body, account_index=9)
    assert taker[0].liquidity == "taker"
    assert taker[0].fee_usd == D("60.4649") * D(50) / D(1_000_000)


def test_next_nonce() -> None:
    # Official OpenAPI field is `nonce` (int64).
    assert parse_next_nonce({"code": 200, "nonce": "17"}) == 17
    assert parse_next_nonce({"code": 200, "nonce": 17}) == 17
    # Official field wins if both are present.
    assert parse_next_nonce({"nonce": 3, "next_nonce": 99}) == 3
    # Unofficial alias kept only so older local fixtures still parse.
    assert parse_next_nonce({"next_nonce": "17"}) == 17
    assert parse_next_nonce({"code": 200}) is None


def test_rh_testnet_account_fixture_exposes_perp_margin_and_keeps_assets() -> None:
    body = json.loads((FIXTURES / "lighter_rh_testnet_account_244_sanitized.json").read_text())
    bals = parse_balances(body)
    by = {r["asset"]: r for r in bals}
    assert by["USDC"]["total"] == D("500.000000") and by["USDC"]["available"] == D("500.000000")
    # USDG is the official RH settlement token in assets[] (spot balance 0) and must not
    # overwrite or replace the USDC-labelled perp-margin row.
    assert by["USDG"]["total"] == D("0.000000") and by["USDG"]["available"] == D("0.000000")
    assert by["ETH"]["total"] == D("1.00000000")
    assert "rhNVDA" in by and "rhSPY" in by
    # top-level row comes first
    assert bals[0]["asset"] == "USDC"
    poss = parse_positions(body)
    btc = next(p for p in poss if p["native_symbol"] == "BTC")
    assert btc["qty"] == D("0.00000") and btc["market_id"] == 4096


def test_balances_prefer_top_level_margin_over_duplicate_usdc_asset() -> None:
    body = {"accounts": [{
        "collateral": "500", "available_balance": "400",
        "assets": [{"symbol": "USDC", "balance": "1", "locked_balance": "0"},
                   {"symbol": "ETH", "balance": "2", "locked_balance": "0.5"}],
    }]}
    bals = parse_balances(body)
    assert [r["asset"] for r in bals] == ["USDC", "ETH"]
    assert bals[0]["total"] == D("500") and bals[0]["available"] == D("400")
    assert bals[1]["total"] == D("2") and bals[1]["available"] == D("1.5")


def test_canceled_status_enum_includes_plain_canceled() -> None:
    assert map_order_status("canceled", D(0)) is OrderStatus.CANCELED
    assert map_order_status("canceled-liquidation", D(0)) is OrderStatus.CANCELED
    assert map_order_status("open", D(0)) is OrderStatus.ACKED


def test_fee_scale_candidates_do_not_pick_a_scale() -> None:
    rows = trade_fee_scale_candidates(D("0.001"), D("60000"), 50, 10)
    assert rows[0]["divisor"] == 1 and rows[0]["taker_fee"] == D(50)
    # 50 / 0.001 / 60000 * 10000 bps = 50 / 60 * 10000
    assert "taker_implied_bps" in rows[0]
    assert any(r["divisor"] == 1_000_000 for r in rows)


def test_canceled_expired_stays_expired_but_dms_accepts_unfilled() -> None:
    """General mapper keeps canceled-expired → EXPIRED; DMS acceptance is broader."""
    assert map_order_status("canceled-expired", D(0)) is OrderStatus.EXPIRED
    empty = VenueOrderState("c", OrderStatus.EXPIRED, D(0), (), None, "canceled-expired")
    assert is_dms_canceled_unfilled(empty)
    filled = VenueOrderState("c", OrderStatus.EXPIRED, D("0.1"), (), None, "canceled-expired")
    assert not is_dms_canceled_unfilled(filled)
    canceled = VenueOrderState("c", OrderStatus.CANCELED, D(0), (), None, "canceled")
    assert is_dms_canceled_unfilled(canceled)
    filled_c = VenueOrderState("c", OrderStatus.CANCELED, D("1"), (), None, "canceled")
    assert not is_dms_canceled_unfilled(filled_c)
    # EXPIRED with the official venue reason (case-insensitive) or an empty reason
    # (mapper only produces EXPIRED from canceled-expired today).
    assert is_dms_canceled_unfilled(VenueOrderState("c", OrderStatus.EXPIRED, D(0), (), None, "CANCELED-EXPIRED"))
    assert is_dms_canceled_unfilled(VenueOrderState("c", OrderStatus.EXPIRED, D(0), (), None, ""))
    open_ = VenueOrderState("c", OrderStatus.ACKED, D(0), (), None, "open")
    assert not is_dms_canceled_unfilled(open_)


def test_trade_fee_usd_formula_and_empty_is_zero() -> None:
    assert LIGHTER_TRADE_FEE_RATE_DIVISOR == D(1_000_000)
    assert trade_fee_usd("19.620480", 350) == D("19.620480") * D(350) / D(1_000_000)
    assert trade_fee_usd("19.620480", 350) == D("0.006867168")
    assert trade_fee_usd("19.614738", "350") == D("0.0068651583")
    assert trade_fee_usd(None, 350) == D(0)
    assert trade_fee_usd("19.620480", None) == D(0)
    assert trade_fee_usd("", 350) == D(0)
    assert trade_fee_usd("19.620480", "") == D(0)
    assert trade_fee_usd("19.620480", 0) == D(0)


def test_parse_trades_empty_fee_is_zero_and_ambiguous_defaults_taker() -> None:
    body = {"code": 200, "trades": [{
        "trade_id": 2, "trade_id_str": "2", "size": "0.001", "price": "60000",
        "usd_amount": "60",
        "ask_account_id": 3, "bid_account_id": 9, "is_maker_ask": False,
        "ask_client_id": 1, "bid_client_id": 2,
        "taker_fee": None, "maker_fee": 10,
    }]}
    # we are the ask, is_maker_ask=False → taker, empty taker_fee → 0
    fills = parse_trades(body, account_index=3)
    assert fills[0].liquidity == "taker" and fills[0].fee_usd == D(0)
    # account_index omitted: maker/taker is ambiguous; historic default is taker
    amb = parse_trades(body)
    assert amb[0].liquidity == "taker"
    assert our_trade_is_maker(body["trades"][0], None) is False
    assert our_trade_is_maker(body["trades"][0], 99) is False  # neither side


def test_sanitized_rh_btc_fee_scale_fixture_reconciles_balance() -> None:
    body = json.loads((FIXTURES / "lighter_rh_testnet_trades_btc_fee_scale_sanitized.json").read_text())
    our = int(body["our_account_index"])
    fills = parse_trades(body, account_index=our)
    assert len(fills) == 2
    assert all(f.liquidity == "taker" for f in fills)
    assert fills[0].fee_usd == D("0.006867168")
    assert fills[1].fee_usd == D("0.0068651583")
    fee_sum = fills[0].fee_usd + fills[1].fee_usd
    assert fee_sum == D("0.0137323263")
    # Operator display rounded each fee to 8 dp; that sum is 0.01373233.
    assert fee_sum.quantize(D("0.00000001")) == D("0.01373233")
    pnl = D("0.005742")
    reconstructed = fee_sum + pnl
    assert reconstructed == D("0.0194743263")
    debit = D(body["observed_usdc_before"]) - D(body["observed_usdc_after"])
    assert debit == D("0.019475")
    residual = debit - reconstructed
    assert residual == D("0.0000006737")
    # fee is taken from usd_amount, not the placeholder size*price (=1)
    assert fills[0].qty == D(1) and fills[0].price == D(1)
    assert fills[0].fee_usd != D("1") * D(350) / D(1_000_000)
