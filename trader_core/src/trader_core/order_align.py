"""Tick / lot alignment for testnet far-touch orders (Decimal only; no I/O).

Buy prices floor to ``tick_size``; sell prices ceil to ``tick_size``.
Quantities floor to ``lot_size``, then bump by whole lots until both
``min_base_amount`` and ``min_quote_amount`` (``qty * price``) are satisfied.
"""
from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_DOWN, Decimal

from trader_core.dec import BPS, ONE, ZERO, require_decimal
from trader_core.models import Side

FAR_BUY_FRACTION = Decimal("0.95")
IOC_PROTECT_BPS = 50


def align_price(raw: Decimal, tick: Decimal, side: Side) -> Decimal:
    """Snap ``raw`` to a tick multiple: floor on buy, ceil on sell."""
    require_decimal("price", raw)
    require_decimal("tick", tick)
    if tick <= ZERO:
        raise ValueError("tick must be positive")
    units = raw / tick
    if side is Side.BUY:
        snapped = units.to_integral_value(rounding=ROUND_DOWN) * tick
    elif side is Side.SELL:
        snapped = units.to_integral_value(rounding=ROUND_CEILING) * tick
    else:
        raise ValueError(f"unsupported side {side!r}")
    if snapped <= ZERO:
        raise ValueError(f"aligned price {snapped} is not positive (raw={raw} tick={tick})")
    return snapped


def far_touch_price(mid: Decimal, tick: Decimal, side: Side, *,
                    fraction: Decimal = FAR_BUY_FRACTION) -> Decimal:
    """Far post-only price: ``mid * fraction`` then tick-aligned for ``side``."""
    require_decimal("mid", mid)
    require_decimal("fraction", fraction)
    if mid <= ZERO:
        raise ValueError("mid must be positive")
    return align_price(mid * fraction, tick, side)


def protective_ioc_price(touch: Decimal, tick: Decimal, side: Side, *,
                         bps: int | Decimal = IOC_PROTECT_BPS) -> Decimal:
    """IOC worst-acceptable limit: ``touch * (1 +/- bps/10_000)``, then buy-ceil / sell-floor.

    Taker rounding is the opposite of :func:`align_price` so the snapped price still
    covers the touch (more likely to fill) without inventing a wider bound than one tick.
    ``bps`` may be an ``int`` or a ``Decimal``.
    """
    require_decimal("touch", touch)
    require_decimal("tick", tick)
    if touch <= ZERO or tick <= ZERO:
        raise ValueError("touch and tick must be positive")
    if isinstance(bps, bool) or not isinstance(bps, (int, Decimal)):
        raise ValueError("bps must be a non-negative int or Decimal")
    bps_d = bps if isinstance(bps, Decimal) else Decimal(bps)
    require_decimal("bps", bps_d)
    if bps_d < ZERO:
        raise ValueError("bps must be a non-negative int or Decimal")
    if side is Side.BUY:
        raw = touch * (ONE + bps_d / BPS)
        snapped = (raw / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    elif side is Side.SELL:
        raw = touch * (ONE - bps_d / BPS)
        snapped = (raw / tick).to_integral_value(rounding=ROUND_DOWN) * tick
    else:
        raise ValueError(f"unsupported side {side!r}")
    if snapped <= ZERO:
        raise ValueError(f"aligned IOC price {snapped} is not positive (touch={touch} tick={tick})")
    return snapped


def align_qty(qty: Decimal, lot: Decimal, price: Decimal, *,
              min_base: Decimal = ZERO, min_quote: Decimal = ZERO) -> Decimal:
    """Floor ``qty`` to ``lot``, then bump by whole lots to meet min base / quote."""
    require_decimal("qty", qty)
    require_decimal("lot", lot)
    require_decimal("price", price)
    require_decimal("min_base", min_base)
    require_decimal("min_quote", min_quote)
    if lot <= ZERO:
        raise ValueError("lot must be positive")
    if price <= ZERO:
        raise ValueError("price must be positive")
    units = (qty / lot).to_integral_value(rounding=ROUND_DOWN)
    if units <= ZERO:
        units = Decimal("1")
    if min_base > ZERO:
        need = (min_base / lot).to_integral_value(rounding=ROUND_CEILING)
        if need > units:
            units = need
    if min_quote > ZERO:
        need = (min_quote / (price * lot)).to_integral_value(rounding=ROUND_CEILING)
        if need > units:
            units = need
    if units <= ZERO:
        units = Decimal("1")
    aligned = units * lot
    if aligned < min_base or (min_quote > ZERO and aligned * price < min_quote):
        raise ValueError(
            f"qty {aligned} still below mins (min_base={min_base} min_quote={min_quote} price={price})"
        )
    return aligned


__all__ = ["FAR_BUY_FRACTION", "IOC_PROTECT_BPS", "align_price", "align_qty", "far_touch_price",
           "protective_ioc_price"]
