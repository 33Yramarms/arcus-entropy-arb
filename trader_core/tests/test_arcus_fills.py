"""Sprint 6A: official Arcus GET /v1/fills parser (sanitized fixture, fake address)."""
from __future__ import annotations

import pathlib
from decimal import Decimal

from trader_core.dec import loads
from trader_core.exec_arcus import parse_arcus_fills
from trader_core.models import VenueId

FIX = pathlib.Path(__file__).parent / "fixtures" / "arcus_fills_sanitized.json"


def test_parse_arcus_fills_reads_only_documented_fields() -> None:
    rows = parse_arcus_fills(loads(FIX.read_text()))
    assert len(rows) == 2                       # third row has no orderId -> skipped
    a, b = rows
    assert a.venue is VenueId.ARCUS and a.trade_id == "900001" and a.client_order_id == "order-test-1"
    assert a.qty == Decimal("0.0002") and a.price == Decimal("59855.2") and a.fee_usd == Decimal("0.00538697")
    assert a.liquidity == "taker" and b.liquidity == "maker"
    assert a.ts_ms == 1796245200123                # createdAt is epoch microseconds
    assert all(isinstance(x.qty, Decimal) and isinstance(x.price, Decimal) for x in rows)


def test_parse_arcus_fills_tolerates_bad_shapes() -> None:
    assert parse_arcus_fills({}) == ()
    assert parse_arcus_fills({"fills": "x"}) == ()
    assert parse_arcus_fills({"fills": [{"tradeId": "1", "orderId": "o", "size": "0", "price": "1", "fee": "0",
                                         "createdAt": 1796245200123456}]}) == ()
