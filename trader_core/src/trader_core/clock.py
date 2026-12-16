"""Injectable clock. This is the ONLY module of the package allowed to read the system time
(static guard: tests/test_static_guard.py)."""
from __future__ import annotations

import time
from typing import Protocol, runtime_checkable


def utc_yyyymmdd(now_ms: int) -> str:
    """UTC calendar date of an integer Unix-ms timestamp. No float, no datetime."""
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative int")
    return time.strftime("%Y-%m-%d", time.gmtime(now_ms // 1000))


def utc_iso(now_ms: int) -> str:
    """UTC timestamp ``YYYY-MM-DDTHH:MM:SS.mmmZ`` from integer Unix milliseconds. No float, no datetime."""
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative int")
    seconds, millis = divmod(now_ms, 1000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds)) + f".{millis:03d}Z"


@runtime_checkable
class Clock(Protocol):
    def now_ms(self) -> int:
        """Current wall-clock time, integer Unix milliseconds."""
        ...


class SystemClock:
    """Real clock: integer ms from ``time.time_ns`` (never the float ``time.time``)."""

    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000


class FakeClock:
    """Deterministic clock for tests / replays. Time only moves when told to (and never backwards)."""

    def __init__(self, start_ms: int = 1_800_000_000_000) -> None:
        if not isinstance(start_ms, int) or isinstance(start_ms, bool):
            raise TypeError("start_ms must be an int")
        self._now = start_ms

    def now_ms(self) -> int:
        return self._now

    def advance(self, ms: int) -> int:
        if not isinstance(ms, int) or isinstance(ms, bool) or ms < 0:
            raise ValueError("advance() takes a non-negative int of milliseconds")
        self._now += ms
        return self._now

    def set(self, ms: int) -> None:
        if not isinstance(ms, int) or isinstance(ms, bool) or ms < self._now:
            raise ValueError("FakeClock never moves backwards")
        self._now = ms


__all__ = ["Clock", "FakeClock", "SystemClock", "utc_iso", "utc_yyyymmdd"]
