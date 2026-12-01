"""Tick / lot alignment — including the RH mid=60378.5 / tick=0.1 regression."""
from decimal import Decimal

import pytest

from trader_core.models import Side
from trader_core.order_align import align_price, align_qty, far_touch_price


def test_far_buy_floors_and_sell_ceils_for_rh_mid_60378_5() -> None:
    mid = Decimal("60378.5")
    tick = Decimal("0.1")
    raw = mid * Decimal("0.95")
    assert raw == Decimal("57359.575")
    assert align_price(raw, tick, Side.BUY) == Decimal("57359.5")
    assert align_price(raw, tick, Side.SELL) == Decimal("57359.6")
    assert far_touch_price(mid, tick, Side.BUY) == Decimal("57359.5")
    assert far_touch_price(mid, tick, Side.SELL) == Decimal("57359.6")


def test_align_qty_floors_then_bumps_to_min_base_and_min_quote() -> None:
    lot = Decimal("0.001")
    price = Decimal("57359.5")
    # 20 / mid roughly 0.000331 → floors to 0, then at least one lot
    q = align_qty(Decimal("0.000331"), lot, price, min_base=Decimal("0"), min_quote=Decimal("0"))
    assert q == lot
    # min_base 0.005 requires five lots
    q = align_qty(Decimal("0.001"), lot, price, min_base=Decimal("0.005"), min_quote=Decimal("0"))
    assert q == Decimal("0.005")
    # min_quote 10 at this price needs one lot (0.001 * 57359.5 >> 10)
    q = align_qty(lot, lot, price, min_base=Decimal("0"), min_quote=Decimal("10"))
    assert q == lot
    # tiny price so one lot is below min_quote=10: bump by whole lots
    cheap = Decimal("100")
    q = align_qty(Decimal("0.001"), Decimal("0.001"), cheap, min_base=Decimal("0"), min_quote=Decimal("10"))
    assert q == Decimal("0.100")
    assert q * cheap >= Decimal("10")


def test_align_rejects_non_positive_tick_or_lot() -> None:
    with pytest.raises(ValueError):
        align_price(Decimal("1"), Decimal("0"), Side.BUY)
    with pytest.raises(ValueError):
        align_qty(Decimal("1"), Decimal("0"), Decimal("1"))
