"""Sprint 3A — per-task supervisor for multi-venue probes (single-venue fault isolation).

Same contract as ``scripts/record_spreads.py::_supervise`` (Sprint 2), kept separate so that script stays untouched:
an unexpected exception in one venue's task is logged as a ``task_crash`` event, ``on_crash`` invalidates that
venue's books, and ONLY that task restarts after ``feeds.Backoff`` (1 s .. 30 s + jitter). Other venues keep running.
``asyncio.CancelledError`` always propagates; a clean return ends supervision."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from phase0_probe.dec import now_ms
from phase0_probe.feeds import Backoff, sleep_or_stop

log = logging.getLogger("phase0.supervisor")
Sink = Callable[[str, str | None, str, str], None]


@dataclass
class TaskHealth:
    crashes: int = 0
    last_error: str | None = None


async def supervise(name: str, factory: Callable[[], Awaitable[Any]], stop: asyncio.Event, sink: Sink, *,
                    health: TaskHealth, venue: str, symbol: str | None = None,
                    on_crash: Callable[[], None] | None = None, backoff: Backoff | None = None) -> None:
    bo = backoff if backoff is not None else Backoff()
    while not stop.is_set():
        bo.connected(now_ms())
        try:
            await factory()
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:                                  # noqa: BLE001 - supervisor boundary by design
            health.crashes += 1
            health.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("task %s crashed", name)
            sink(venue, symbol, "task_crash", f"{name}: {health.last_error}"[:300])
            if on_crash is not None:
                on_crash()
            if stop.is_set():
                return
            await sleep_or_stop(stop, bo.next_delay_ms(now_ms()))
