"""Decimal helpers (floats are refused everywhere)."""
from __future__ import annotations

import json
from decimal import ROUND_DOWN, Decimal, InvalidOperation, getcontext
from typing import Any

getcontext().prec = 40

ZERO = Decimal(0)
ONE = Decimal(1)
TWO = Decimal(2)
BPS = Decimal(10_000)


def D(value: Any) -> Decimal:
    """Strict Decimal conversion from str / int / Decimal. Floats and bools are refused; non-finite is refused."""
    if isinstance(value, bool):
        raise TypeError("bool is not a number")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"non-finite decimal: {value!r}")
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            d = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a decimal string: {value!r}") from exc
        if not d.is_finite():
            raise ValueError(f"non-finite decimal: {value!r}")
        return d
    raise TypeError(f"refusing to convert {type(value).__name__} to Decimal (floats are forbidden)")


def D_opt(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    return D(value)


def require_decimal(name: str, value: Any, *, positive: bool = False, non_negative: bool = False) -> None:
    """Type guard used by the frozen models: the value must ALREADY be a finite Decimal (no silent coercion)."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError(f"{name} must be a finite Decimal, got {type(value).__name__}")
    if positive and value <= ZERO:
        raise ValueError(f"{name} must be > 0, got {value}")
    if non_negative and value < ZERO:
        raise ValueError(f"{name} must be >= 0, got {value}")


def loads(raw: str | bytes) -> Any:
    """JSON decode with Decimal for every non-integer number (never float)."""
    return json.loads(raw, parse_float=Decimal)


def dstr(value: Decimal | None) -> str | None:
    """Exact text form for storage (never scientific notation surprises for typical magnitudes)."""
    return None if value is None else format(value, "f")


def floor_to_step(qty: Decimal, step: Decimal) -> Decimal:
    if step <= ZERO:
        raise ValueError("step must be positive")
    return (qty / step).to_integral_value(rounding=ROUND_DOWN) * step


def bps_of(numerator: Decimal, denominator: Decimal) -> Decimal:
    if denominator == ZERO:
        raise ZeroDivisionError("bps reference is zero")
    return numerator / denominator * BPS
