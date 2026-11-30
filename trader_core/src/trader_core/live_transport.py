"""Thin READ-ONLY network transport (Sprint 4A). The ONLY module of ``trader_core`` that opens sockets.

Boundary (static guard, tests/test_static_guard.py): ``adapters/`` stay pure Sans-I/O state machines. This module
owns the connections and does nothing but move bytes:

    websocket text frame --(trader_core.dec.loads: Decimal, never float)--> MultiVenueAggregator.on_message()
         ^                                                                              |
         +------------- FeedResult.outgoing (control frames the adapter asked for) -----+

* One connection per venue (``VenueSession``); each runs its own reconnect loop, so a crash, a watchdog timeout or a
  reconnect request on one venue never touches the other two (single-venue fault isolation, Sprint 2 rule).
* Keepalive is taken verbatim from the adapter's :class:`KeepAlivePolicy`: native websocket ping frames
  (``ping_interval``) for Arcus / Lighter, the documented application ``{"method": "ping"}`` for Hyperliquid. Lighter
  never receives a JSON ping (it counts toward the 200 client messages / minute).
* Watchdog: no frame at all for ``keepalive.watchdog_ms`` -> reconnect. ``FeedResult.reconnect`` -> reconnect.
* Reconnect backoff (Sprint 2, integer ms): 1 s doubling to a 30 s cap with jitter, reset after 60 s stable.
* Every connect / disconnect / adapter event is forwarded to the optional :class:`~trader_core.storage.AsyncStore`
  write queue (non-blocking) and to an optional frame tap (diagnostics, e.g. scripts/smoke_live_adapters.py).
* Public REST (read-only GETs / HL ``info`` POSTs) used by the startup spec check (``registry_sync``) also lives here;
  the parsing / comparison logic is pure and lives in ``registry_sync.py``.

Endpoints (verified in Sprint 1–3A, phase0_probe/src/phase0_probe/venues.py and lighter.py): Arcus
``wss://api.arcus.xyz/v1/ws`` + ``https://api.arcus.xyz/v1/markets``; Hyperliquid ``wss://api.hyperliquid.xyz/ws`` +
``POST https://api.hyperliquid.xyz/info``; Lighter ``wss://mainnet.zklighter.elliot.ai/stream?readonly=true`` (the
plain URL answers HTTP 400 / code 20558 "restricted jurisdiction" from US IPs; the documented read-only URL works) +
``https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails``. Nothing here is authenticated; no key is read.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass, field
from typing import Any, Callable

import aiohttp
import websockets

from trader_core.aggregator import MultiVenueAggregator
from trader_core.clock import Clock
from trader_core.dec import loads
from trader_core.models import VenueId

log = logging.getLogger("trader_core.live_transport")

ARCUS_WS = "wss://api.arcus.xyz/v1/ws"
ARCUS_REST = "https://api.arcus.xyz"
HL_WS = "wss://api.hyperliquid.xyz/ws"
HL_INFO = "https://api.hyperliquid.xyz/info"
LIGHTER_WS = "wss://mainnet.zklighter.elliot.ai/stream?readonly=true"
LIGHTER_REST = "https://mainnet.zklighter.elliot.ai/api/v1"
WS_URLS = {VenueId.ARCUS: ARCUS_WS, VenueId.HYPERLIQUID: HL_WS, VenueId.LIGHTER: LIGHTER_WS}

BACKOFF_BASE_MS = 1_000
BACKOFF_CAP_MS = 30_000
BACKOFF_STABLE_MS = 60_000
RECV_POLL_MS = 1_000             # recv() wake-up so watchdog / ping deadlines are checked at least once a second
OPEN_TIMEOUT_S = 15
PING_TIMEOUT_S = 20
MAX_FRAME_BYTES = 2 ** 24
REST_TIMEOUT_S = 20

CONN_ERRORS: tuple[type[BaseException], ...] = (OSError, websockets.WebSocketException, asyncio.TimeoutError)

FrameTap = Callable[[VenueId, int, str, Any], None]          # (venue, recv_ms, raw text, decoded or None)
EventTap = Callable[[VenueId, str, str], None]               # (venue, kind, detail)


class Backoff:
    """Exponential reconnect backoff with jitter, integer ms (identical policy to phase0_probe.feeds.Backoff).

    Attempt n waits ``raw = min(cap, base * 2**n)`` + ``U[0, raw // 5]``; a delay above the cap is redrawn from
    ``[cap - cap // 10, cap]``. A session that stayed up >= ``stable_ms`` resets the attempt counter."""

    def __init__(self, base_ms: int = BACKOFF_BASE_MS, cap_ms: int = BACKOFF_CAP_MS,
                 stable_ms: int = BACKOFF_STABLE_MS, rng: random.Random | None = None) -> None:
        self.base_ms, self.cap_ms, self.stable_ms = base_ms, cap_ms, stable_ms
        self.rng = rng if rng is not None else random.Random()
        self.attempt = 0
        self.connected_ms: int | None = None

    def connected(self, now: int) -> None:
        self.connected_ms = now

    def next_delay_ms(self, now: int) -> int:
        if self.connected_ms is not None and now - self.connected_ms >= self.stable_ms:
            self.attempt = 0
        self.connected_ms = None
        raw = min(self.cap_ms, self.base_ms << min(self.attempt, 30))
        delay = raw + self.rng.randint(0, raw // 5)
        if delay > self.cap_ms:
            delay = self.cap_ms - self.rng.randint(0, self.cap_ms // 10)
        self.attempt += 1
        return delay


class ReconnectRequested(Exception):
    """The adapter (FeedResult.reconnect) or the watchdog asked for a fresh connection."""


async def sleep_ms(stop: asyncio.Event, delay_ms: int) -> None:
    """Wait ``delay_ms`` or until ``stop`` is set (the seconds conversion is a timeout, never a money value)."""
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay_ms / 1000)
    except asyncio.TimeoutError:
        pass


@dataclass
class SessionStats:
    connects: int = 0
    disconnects: int = 0
    frames: int = 0
    bytes: int = 0
    decode_errors: int = 0
    sent: int = 0
    json_pings: int = 0
    watchdog_reconnects: int = 0
    adapter_reconnects: int = 0
    conn_errors: int = 0
    unexpected_errors: int = 0
    last_error: str = ""
    sent_log: list[str] = field(default_factory=list)       # every client text frame (audit trail; capped)


class VenueSession:
    """One read-only websocket connection for one venue, driving that venue's adapter through the aggregator."""

    def __init__(self, venue: VenueId, aggregator: MultiVenueAggregator, clock: Clock, *, url: str | None = None,
                 store: Any = None, frame_tap: FrameTap | None = None, event_tap: EventTap | None = None,
                 backoff: Backoff | None = None) -> None:
        if venue not in aggregator.adapters:
            raise ValueError(f"aggregator has no adapter for {venue.name}")
        self.venue, self.agg, self.clock = venue, aggregator, clock
        self.adapter = aggregator.adapters[venue]
        self.url = url or WS_URLS[venue]
        self.store, self.frame_tap, self.event_tap = store, frame_tap, event_tap
        self.backoff = backoff or Backoff()
        self.stats = SessionStats()

    # ------------------------------------------------------------------ helpers
    def _event(self, kind: str, detail: str, level: str = "INFO") -> None:
        if self.store is not None:
            self.store.record_event(kind, detail[:500], level=level, venue=self.venue.value)
        if self.event_tap is not None:
            self.event_tap(self.venue, kind, detail)

    async def _send(self, ws: Any, msg: dict[str, Any]) -> None:
        text = json.dumps(msg)
        await ws.send(text)
        self.stats.sent += 1
        if len(self.stats.sent_log) < 1_000:
            self.stats.sent_log.append(text)

    # ------------------------------------------------------------------ loop
    async def run(self, stop: asyncio.Event) -> None:
        """Reconnect loop. Never raises (except cancellation): every failure stays inside this venue."""
        while not stop.is_set():
            reason = "stopped"
            try:
                await self._session(stop)
            except ReconnectRequested as exc:
                reason = f"reconnect: {exc}"
            except CONN_ERRORS as exc:
                self.stats.conn_errors += 1
                reason = f"conn_error: {type(exc).__name__}: {exc}"
            except asyncio.CancelledError:
                self._disconnected("cancelled")
                raise
            except Exception as exc:                      # noqa: BLE001 — isolation boundary per venue
                self.stats.unexpected_errors += 1
                reason = f"unexpected: {type(exc).__name__}: {exc}"
                log.exception("%s session crashed (isolated)", self.venue.name)
            self.stats.last_error = reason
            self._disconnected(reason)
            if stop.is_set():
                break
            delay = self.backoff.next_delay_ms(self.clock.now_ms())
            self._event("backoff", f"{delay} ms after {reason}", "WARNING")
            await sleep_ms(stop, delay)

    def _disconnected(self, reason: str) -> None:
        if self.adapter.connected:
            self.stats.disconnects += 1
            self.agg.on_disconnected(self.venue, reason)
            self._event("disconnected", reason, "WARNING")

    async def _session(self, stop: asyncio.Event) -> None:
        ka = self.adapter.keepalive
        async with websockets.connect(self.url, max_size=MAX_FRAME_BYTES, ping_interval=ka.native_ping_interval_s,
                                      ping_timeout=PING_TIMEOUT_S if ka.native_ping_interval_s else None,
                                      open_timeout=OPEN_TIMEOUT_S, close_timeout=5) as ws:
            now = self.clock.now_ms()
            self.backoff.connected(now)
            self.stats.connects += 1
            for msg in self.agg.on_connected(self.venue):
                await self._send(ws, msg)
            self._event("connected", self.url)
            last_ping = last_rx = now
            while not stop.is_set():
                now = self.clock.now_ms()
                if now - last_rx > ka.watchdog_ms:
                    self.stats.watchdog_reconnects += 1
                    raise ReconnectRequested(f"watchdog: no frame for {now - last_rx} ms > {ka.watchdog_ms} ms")
                if ka.json_ping_interval_ms is not None and ka.json_ping_message is not None \
                        and now - last_ping >= ka.json_ping_interval_ms:
                    await ws.send(ka.json_ping_message)
                    self.stats.json_pings += 1
                    last_ping = now
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=RECV_POLL_MS / 1000)
                except asyncio.TimeoutError:
                    continue
                last_rx = self.clock.now_ms()
                await self._on_raw(ws, raw, last_rx)

    async def _on_raw(self, ws: Any, raw: Any, recv_ms: int) -> None:
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        self.stats.frames += 1
        self.stats.bytes += len(text)
        try:
            msg = loads(text)
        except ValueError as exc:
            self.stats.decode_errors += 1
            if self.frame_tap is not None:
                self.frame_tap(self.venue, recv_ms, text, None)
            self._event("decode_error", f"{exc}: {text[:200]}", "WARNING")
            return
        if self.frame_tap is not None:
            self.frame_tap(self.venue, recv_ms, text, msg)
        if not isinstance(msg, dict):
            return
        res = self.agg.on_message(self.venue, msg)
        for out in res.outgoing:
            await self._send(ws, out)
        for kind, sym, detail in res.events:
            self._event(kind, f"{sym or '-'}: {detail}", "WARNING" if res.error else "INFO")
        if res.reconnect:
            self.stats.adapter_reconnects += 1
            raise ReconnectRequested("adapter requested a fresh connection")


class LiveTransport:
    """Runs one :class:`VenueSession` per configured venue until ``stop`` is set (per-venue fault isolation)."""

    def __init__(self, aggregator: MultiVenueAggregator, clock: Clock, *, store: Any = None,
                 frame_tap: FrameTap | None = None, event_tap: EventTap | None = None,
                 urls: dict[VenueId, str] | None = None, venues: tuple[VenueId, ...] | None = None,
                 backoff_factory: Callable[[], Backoff] | None = None) -> None:
        chosen = venues if venues is not None else tuple(aggregator.adapters)
        self.sessions = {v: VenueSession(v, aggregator, clock, url=(urls or {}).get(v), store=store,
                                         frame_tap=frame_tap, event_tap=event_tap,
                                         backoff=backoff_factory() if backoff_factory else None) for v in chosen}

    async def run(self, stop: asyncio.Event) -> None:
        tasks = [asyncio.create_task(s.run(stop), name=f"live.{v.value}") for v, s in self.sessions.items()]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------------------------- public REST (specs)
@dataclass(frozen=True)
class SpecBodies:
    """Raw decoded (Decimal) bodies of the public spec endpoints, for :mod:`trader_core.registry_sync`."""
    fetched_ms: int
    arcus_markets: Any
    hl_meta: dict[str, Any]          # dex name ("" = core) -> metaAndAssetCtxs body
    hl_spot_meta: Any
    lighter_order_book_details: Any


async def _get_json(session: aiohttp.ClientSession, url: str) -> Any:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=REST_TIMEOUT_S)) as r:
        r.raise_for_status()
        return loads(await r.read())


async def _hl_info(session: aiohttp.ClientSession, body: dict[str, Any]) -> Any:
    async with session.post(HL_INFO, json=body, timeout=aiohttp.ClientTimeout(total=REST_TIMEOUT_S)) as r:
        r.raise_for_status()
        return loads(await r.read())


async def fetch_spec_bodies(clock: Clock, hl_dexes: tuple[str, ...] = ("", "io")) -> SpecBodies:
    """GET Arcus ``/v1/markets``, HL ``metaAndAssetCtxs`` (per dex) + ``spotMeta`` (collateral token names) and
    Lighter ``/orderBookDetails``. Read-only, unauthenticated."""
    async with aiohttp.ClientSession() as s:
        arcus, lighter, spot, *metas = await asyncio.gather(
            _get_json(s, f"{ARCUS_REST}/v1/markets"), _get_json(s, f"{LIGHTER_REST}/orderBookDetails"),
            _hl_info(s, {"type": "spotMeta"}),
            *[_hl_info(s, {"type": "metaAndAssetCtxs", **({"dex": d} if d else {})}) for d in hl_dexes])
    return SpecBodies(clock.now_ms(), arcus, dict(zip(hl_dexes, metas)), spot, lighter)


__all__ = ["ARCUS_WS", "HL_WS", "LIGHTER_WS", "Backoff", "LiveTransport", "ReconnectRequested", "SessionStats",
           "SpecBodies", "VenueSession", "fetch_spec_bodies", "sleep_ms"]
