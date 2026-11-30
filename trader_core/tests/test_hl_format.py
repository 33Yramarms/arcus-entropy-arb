"""Sprint 4A: Hyperliquid price / size formatter vs the official tick-and-lot-size rule (docs snapshot)."""
from __future__ import annotations

import random
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP, Decimal

import pytest

from trader_core.hl_format import (HlFormatError, allowed_price_decimals, conservative_price_rounding, format_price,
                                   format_size, is_valid_price, is_valid_size, max_price_decimals, significant_figures,
                                   to_wire)

D = Decimal
E = ROUND_HALF_EVEN


@pytest.mark.parametrize("px,szd,spot,ok", [
    # the doc's own examples (perp)
    ("1234.5", 0, False, True), ("1234.56", 0, False, False),
    ("0.001234", 0, False, True), ("0.0012345", 0, False, False),
    ("0.01234", 1, False, True), ("0.012345", 1, False, False),
    ("123456", 0, False, True), ("12345.6", 0, False, False),
    # spot: 8 − szDecimals
    ("0.0001234", 0, True, True), ("0.0001234", 1, True, True), ("0.0001234", 3, True, False),
    ("0.0001234", 2, True, False),          # formula (8−2=6 < 7 decimals); doc wording ambiguous at 2
    # trailing zeros do not count, integers always valid
    ("1234.50", 0, False, True), ("1234.0", 5, False, True), ("99999999", 5, False, True),
    ("10.5", 5, False, True), ("10.55", 5, False, False),      # BTC-like szDecimals 5 -> 1 decimal max
])
def test_validity_matches_doc_examples(px: str, szd: int, spot: bool, ok: bool) -> None:
    assert is_valid_price(D(px), szd, spot) is ok


def test_max_decimals_and_bounds() -> None:
    assert [max_price_decimals(s) for s in range(7)] == [6, 5, 4, 3, 2, 1, 0]
    assert max_price_decimals(2, is_spot=True) == 6
    for bad in (-1, 7, True, "3"):
        with pytest.raises(HlFormatError):
            max_price_decimals(bad)              # type: ignore[arg-type]
    assert max_price_decimals(8, is_spot=True) == 0


@pytest.mark.parametrize("px,szd,rounding,want", [
    ("12345.6", 0, E, "12346"),            # 5 sig figs exhausted -> integer grid
    ("123456.7", 0, E, "123457"),          # >= 1e5: integer (always allowed) is finer than 5 sig figs (123460)
    ("123456.7", 5, ROUND_DOWN, "123456"),
    ("58067.15", 5, ROUND_DOWN, "58067"),  # live BTC (szDecimals 5)
    ("58067.15", 5, ROUND_UP, "58068"),
    ("151.2749", 3, ROUND_UP, "151.28"),   # live io:NVDA (szDecimals 3): 5 sig -> 2 decimals
    ("151.2749", 3, ROUND_DOWN, "151.27"),
    ("90.4851", 4, E, "90.49"),            # io:SNDK szDecimals 4 -> max 2 decimals
    ("9.99995", 0, E, "10"),               # carry into a new power of ten -> re-grid
    ("0.0012345", 0, ROUND_UP, "0.001235"),
    ("0.0012345", 0, ROUND_DOWN, "0.001234"),
    ("0.00001234567", 0, E, "0.000012"),   # 6-decimal cap beats 5 sig figs
    ("0.00001234567", 1, ROUND_UP, "0.00002"),
    ("1.23456789", 5, ROUND_HALF_UP, "1.2"),
    ("1.25", 5, ROUND_HALF_EVEN, "1.2"),   # banker's rounding is the caller's explicit choice
    ("1.25", 5, ROUND_HALF_UP, "1.3"),
    ("3", 2, E, "3"), ("2500000.25", 0, E, "2500000"),
])
def test_format_price(px: str, szd: int, rounding: str, want: str) -> None:
    out = format_price(D(px), szd, rounding=rounding)
    assert to_wire(out) == want
    assert is_valid_price(out, szd)


def test_extreme_low_prices_raise_or_round_up() -> None:
    with pytest.raises(HlFormatError):
        format_price(D("0.0000004"), 0, rounding=ROUND_DOWN)     # below the 1e-6 grid
    assert to_wire(format_price(D("0.0000004"), 0, rounding=ROUND_UP)) == "0.000001"
    with pytest.raises(HlFormatError):
        format_price(D("0.04"), 5, rounding=ROUND_HALF_EVEN)       # szDecimals 5 -> 1 decimal -> 0.0
    with pytest.raises(HlFormatError):
        format_price(D("0.4"), 6, rounding=ROUND_DOWN)             # szDecimals 6 -> integers only
    assert format_price(D("0.4"), 6, rounding=ROUND_UP) == D(1)


def test_rounding_mode_is_mandatory_and_inputs_strict() -> None:
    with pytest.raises(TypeError):
        format_price(D("1.5"), 2)                                  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        format_price(1.5, 2, rounding=E)                           # type: ignore[arg-type]
    with pytest.raises(HlFormatError):
        format_price(D("-1"), 2, rounding=E)
    with pytest.raises(TypeError):
        is_valid_price(D("NaN"), 2)


def test_conservative_rounding_never_worse_than_limit() -> None:
    assert conservative_price_rounding(True) == ROUND_DOWN and conservative_price_rounding(False) == ROUND_UP
    for px in ("151.2749", "58067.15", "0.0012345", "9.99995"):
        for szd in (0, 3, 5):
            if D(px) < D(1).scaleb(-max_price_decimals(szd)):
                continue                                           # below the grid: covered by the raise test
            buy = format_price(D(px), szd, rounding=conservative_price_rounding(True))
            sell = format_price(D(px), szd, rounding=conservative_price_rounding(False))
            assert buy <= D(px) <= sell


def test_randomised_sweep_always_valid_and_within_one_step() -> None:
    rng = random.Random(4)
    for _ in range(3_000):
        szd = rng.randint(0, 5)
        px = D(rng.randint(1, 10 ** 9)).scaleb(-rng.randint(0, 12))
        for mode in (ROUND_DOWN, ROUND_UP, ROUND_HALF_EVEN):
            try:
                out = format_price(px, szd, rounding=mode)
            except HlFormatError:
                assert px < D(1).scaleb(-max_price_decimals(szd)) and mode != ROUND_UP
                continue
            assert is_valid_price(out, szd)
            step = D(1).scaleb(-allowed_price_decimals(px, szd))
            assert abs(out - px) <= step, (px, szd, mode, out)
            if mode == ROUND_DOWN:
                assert out <= px
            if mode == ROUND_UP:
                assert out >= px


def test_significant_figures() -> None:
    assert [significant_figures(D(x)) for x in ("100000", "123456", "120", "1234.50", "0.001234", "7")] == \
        [1, 6, 2, 5, 4, 1]


@pytest.mark.parametrize("sz,szd,rounding,want", [
    ("1.0019", 3, ROUND_DOWN, "1.001"), ("1.0019", 3, ROUND_UP, "1.002"), ("0.51703", 5, ROUND_DOWN, "0.51703"),
    ("12.9", 0, ROUND_DOWN, "12"), ("357.9375", 3, ROUND_HALF_EVEN, "357.938"),
])
def test_format_size(sz: str, szd: int, rounding: str, want: str) -> None:
    out = format_size(D(sz), szd, rounding=rounding)
    assert to_wire(out) == want and is_valid_size(out, szd)


def test_size_default_rounds_down_and_rejects_zero() -> None:
    assert format_size(D("1.0009"), 3) == D("1.000")
    assert is_valid_size(D("1.001"), 3) and not is_valid_size(D("1.0001"), 3)
    with pytest.raises(HlFormatError):
        format_size(D("0.0004"), 3)
    with pytest.raises(HlFormatError):
        format_size(D("1"), -1)


def test_to_wire_strips_zeros_and_exponents() -> None:
    assert to_wire(D("1E+5")) == "100000"
    assert to_wire(D("0.00120")) == "0.0012"
    assert to_wire(D("151.280")) == "151.28"
    assert to_wire(D("-0")) == "0"
    with pytest.raises(TypeError):
        to_wire(D("Infinity"))
