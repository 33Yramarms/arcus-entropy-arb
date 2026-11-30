"""Hyperliquid price / size formatter (Sprint 4A, PURE, Decimal only).

Official rule (hyperliquid-docs for-developers/api/tick-and-lot-size.md, snapshot
``trader_core/docs_snapshot/hl_tick-and-lot-size_20261201.md``, identical to the Sprint 1 snapshot):

    "Prices can have up to 5 significant figures, but no more than MAX_DECIMALS - szDecimals decimal places where
     MAX_DECIMALS is 6 for perps and 8 for spot. Integer prices are always allowed, regardless of the number of
     significant figures. E.g. 123456 is a valid price even though 12345.6 is not."
    "Sizes are rounded to the szDecimals of that asset."
    "if implementing [request encoding], trailing zeroes should be removed."

Implementation:
* :func:`is_valid_price` — integer -> valid; otherwise significant digits <= 5 AND decimal places
  <= ``MAX_DECIMALS − szDecimals`` (normalised, so ``1234.50`` counts as ``1234.5``).
* :func:`format_price` — allowed decimals = ``min(MAX_DECIMALS − szDecimals, 5 − 1 − adjusted_exponent)``; when
  that is <= 0 (price >= 10 000 with a fractional part, or the decimal budget is exhausted) the price is rounded to
  an INTEGER, the finest valid grid there (``123456.7`` -> ``123457``, which is valid because integers are always
  allowed, and closer than the 5-significant-figure ``123460``). The rounding mode is a REQUIRED keyword:
  callers choose explicitly. :func:`conservative_price_rounding` gives the never-worse-than-intended choice
  (buy -> ``ROUND_DOWN``, sell -> ``ROUND_UP``). A result that rounds to 0 raises :class:`HlFormatError`.
* :func:`format_size` — quantised to ``10^-szDecimals``, default ``ROUND_DOWN`` (never larger than intended);
  a size that rounds to 0 raises.
* :func:`to_wire` — plain decimal string with trailing zeros removed (``"123457"``, ``"0.0012"``), never exponent
  notation.
Spot note: ``is_spot=True`` switches MAX_DECIMALS to 8. The doc's spot example ("0.0001234 is valid if szDecimals is
0 or 1, but not if szDecimals is greater than 2") is inconsistent at szDecimals = 2 (8 − 2 = 6 < 7 decimals);
the formula is implemented (szDecimals 2 -> invalid) — TODO: VERIFY_FROM_DOCS if spot is ever used.
"""
from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_UP, Decimal

from trader_core.dec import ONE, ZERO

PERP_MAX_DECIMALS = 6
SPOT_MAX_DECIMALS = 8
MAX_SIG_FIGS = 5


class HlFormatError(ValueError):
    pass


def _check(px: Decimal, name: str) -> None:
    if not isinstance(px, Decimal) or not px.is_finite():
        raise TypeError(f"{name} must be a finite Decimal")
    if px <= ZERO:
        raise HlFormatError(f"{name} must be > 0, got {px}")


def max_price_decimals(sz_decimals: int, is_spot: bool = False) -> int:
    top = SPOT_MAX_DECIMALS if is_spot else PERP_MAX_DECIMALS
    if not isinstance(sz_decimals, int) or isinstance(sz_decimals, bool) or not 0 <= sz_decimals <= top:
        raise HlFormatError(f"szDecimals must be an int in [0, {top}], got {sz_decimals!r}")
    return top - sz_decimals


def _decimal_places(d: Decimal) -> int:
    exp = d.normalize().as_tuple().exponent
    assert isinstance(exp, int)
    return max(0, -exp)


def significant_figures(d: Decimal) -> int:
    n = d.normalize()
    digits = n.as_tuple().digits
    if n == n.to_integral_value():
        return len(str(int(abs(n))).rstrip("0")) or 1
    return len(digits)


def is_valid_price(px: Decimal, sz_decimals: int, is_spot: bool = False) -> bool:
    _check(px, "price")
    max_dec = max_price_decimals(sz_decimals, is_spot)
    if px == px.to_integral_value():
        return True                                       # integer prices are always allowed
    return significant_figures(px) <= MAX_SIG_FIGS and _decimal_places(px) <= max_dec


def allowed_price_decimals(px: Decimal, sz_decimals: int, is_spot: bool = False) -> int:
    """Decimal places a price of this magnitude may carry (0 = integer grid)."""
    _check(px, "price")
    return max(0, min(max_price_decimals(sz_decimals, is_spot), MAX_SIG_FIGS - 1 - px.adjusted()))


def format_price(px: Decimal, sz_decimals: int, *, rounding: str, is_spot: bool = False) -> Decimal:
    """Round ``px`` onto the valid HL price grid with the caller-chosen ``rounding`` (decimal.ROUND_*)."""
    _check(px, "price")
    if px == px.to_integral_value():
        return px.quantize(ONE)
    dec = allowed_price_decimals(px, sz_decimals, is_spot)
    out = px.quantize(ONE.scaleb(-dec), rounding=rounding)
    if out <= ZERO:
        raise HlFormatError(f"price {px} rounds to {out} on the {dec}-decimal grid (szDecimals={sz_decimals})")
    if not is_valid_price(out, sz_decimals, is_spot):
        # rounding carried into a new power of ten (e.g. 9.99995 -> 10.0000): re-grid once at the new magnitude
        out = out.quantize(ONE.scaleb(-allowed_price_decimals(out, sz_decimals, is_spot)), rounding=rounding)
    if not is_valid_price(out, sz_decimals, is_spot):       # pragma: no cover — defensive, proven by tests
        raise HlFormatError(f"internal: {out} still invalid")
    return out.quantize(ONE) if out == out.to_integral_value() else out


def format_size(sz: Decimal, sz_decimals: int, *, rounding: str = ROUND_DOWN) -> Decimal:
    _check(sz, "size")
    if not isinstance(sz_decimals, int) or isinstance(sz_decimals, bool) or sz_decimals < 0:
        raise HlFormatError(f"szDecimals must be a non-negative int, got {sz_decimals!r}")
    out = sz.quantize(ONE.scaleb(-sz_decimals), rounding=rounding)
    if out <= ZERO:
        raise HlFormatError(f"size {sz} rounds to 0 at szDecimals={sz_decimals}")
    return out


def is_valid_size(sz: Decimal, sz_decimals: int) -> bool:
    _check(sz, "size")
    return _decimal_places(sz) <= sz_decimals


def conservative_price_rounding(is_buy: bool) -> str:
    """Never worse than the intended limit: a buy is rounded DOWN, a sell UP."""
    return ROUND_DOWN if is_buy else ROUND_UP


def to_wire(d: Decimal) -> str:
    """Plain string without trailing zeros or exponent (``Decimal('1E+5')`` -> ``'100000'``)."""
    if not isinstance(d, Decimal) or not d.is_finite():
        raise TypeError("to_wire needs a finite Decimal")
    s = format(d.normalize(), "f")
    return "0" if s in ("-0", "0") else s


__all__ = ["MAX_SIG_FIGS", "PERP_MAX_DECIMALS", "SPOT_MAX_DECIMALS", "HlFormatError", "allowed_price_decimals",
           "conservative_price_rounding", "format_price", "format_size", "is_valid_price", "is_valid_size",
           "max_price_decimals", "significant_figures", "to_wire"]
