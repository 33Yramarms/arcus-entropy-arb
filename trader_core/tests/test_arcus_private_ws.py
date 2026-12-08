from __future__ import annotations

from decimal import Decimal

from trader_core.exec_arcus import _parse_arcus_ws
from trader_core.oms import EventKind


def test_parse_arcus_ws_user_fills_channel_data() -> None:
    frame = {
        "type": "channel_data",
        "channel": "userFills",
        "id": "0xabcd",
        "accountIndex": 0,
        "market": "CRCL-USD",
        "contents": {
            "isSnapshot": False,
            "fills": [
                {
                    "tradeId": "18001653",
                    "orderId": "78ca798fe0ba44f6",
                    "clientId": "c-101",
                    "side": "SELL",
                    "size": "0.254",
                    "price": "47.13",
                    "fee": "0",
                    "role": "MAKER",
                    "createdAt": 1712345679000000,
                }
            ],
        },
    }
    evs = _parse_arcus_ws(frame)
    assert len(evs) == 1
    ev = evs[0]
    assert ev.kind is EventKind.FILL
    assert ev.client_order_id == "c-101"
    assert ev.exchange_order_id == "78ca798fe0ba44f6"
    assert ev.ts_ms == 1712345679000
    assert ev.fill is not None
    assert ev.fill.qty == Decimal("0.254")
    assert ev.fill.price == Decimal("47.13")
    assert ev.fill.fee_usd == Decimal("0")
    assert ev.fill.liquidity == "maker"


def test_parse_arcus_ws_ignores_snapshots() -> None:
    snap_fills = {
        "type": "channel_data",
        "channel": "userFills",
        "contents": {"isSnapshot": True, "fills": [{"clientId": "old", "size": "1", "price": "10", "tradeId": "1"}]},
    }
    snap_sub = {
        "type": "subscribed",
        "channel": "orders",
        "contents": {"openOrders": [{"clientId": "old", "status": "OPEN"}]},
    }
    assert _parse_arcus_ws(snap_fills) == []
    assert _parse_arcus_ws(snap_sub) == []


def test_parse_arcus_ws_orders_cancel_and_expired() -> None:
    cancel_frame = {
        "type": "channel_data",
        "channel": "orders",
        "contents": {
            "clientId": "c-202",
            "orderId": "ord-2",
            "status": "MARGIN_CANCELED",
            "updatedAt": 1712345679000000,
        },
    }
    exp_frame = {
        "type": "channel_data",
        "channel": "orders",
        "contents": {
            "clientId": "c-203",
            "orderId": "ord-3",
            "status": "REJECTED",
            "rejectionReason": "EXPIRED",
            "updatedAt": 1712345679000000,
        },
    }
    e1 = _parse_arcus_ws(cancel_frame)
    e2 = _parse_arcus_ws(exp_frame)
    assert len(e1) == 1 and e1[0].kind is EventKind.CANCELED
    assert len(e2) == 1 and e2[0].kind is EventKind.EXPIRED
