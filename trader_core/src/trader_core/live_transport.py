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
* Sprint 5A (all read-only, unauthenticated, parsing stays pure in the adapters / ``peg_feed``):
  - adapter housekeeping: ``MultiVenueAggregator.on_tick`` every ``TICK_MS`` per session (Arcus per-market silence
    -> rebuild of that market only; HL pending reconciliation);
  - HL REST ``l2Book`` reconciliation (:class:`RestReconcile`): every ``HL_RECONCILE_EVERY_MS`` (60 s) per coin
    (coins staggered across the minute) the session POSTs ``{"type": "l2Book", "coin": c}`` to ``/info`` (weight 2,
    hl_rate_limits.md) and feeds the body to ``MultiVenueAggregator.on_rest_snapshot``; a mismatch makes the adapter
    invalidate the coin and the session sends the resulting unsubscribe / subscribe frames;
  - :class:`PegPoller`: Kraken public ``Ticker`` (USDCUSD / USDTUSD / USDGUSD) every 30 s into
    :class:`trader_core.peg_feed.PegFeed`; a failed poll is a WARNING event and the feed is DEGRADED (the RiskEngine
    fails closed once the last good snapshot is older than ``max_peg_age_ms``).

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
from typing import Any, Awaitable, Callable
from urllib.parse import quote as url_quote

import aiohttp
import websockets

from trader_core.adapters.base import FeedResult
from trader_core.adapters.hyperliquid import HL_RECONCILE_EVERY_MS
from trader_core.aggregator import MultiVenueAggregator
from trader_core.clock import Clock
from trader_core.dec import loads
from trader_core.models import VenueId
from trader_core.peg_feed import PegFeed, kraken_ticker_query

log = logging.getLogger("trader_core.live_transport")

ARCUS_WS = "wss://api.arcus.xyz/v1/ws"
ARCUS_REST = "https://api.arcus.xyz"
HL_WS = "wss://api.hyperliquid.xyz/ws"
HL_INFO = "https://api.hyperliquid.xyz/info"
LIGHTER_WS = "wss://mainnet.zklighter.elliot.ai/stream?readonly=true"
LIGHTER_REST = "https://mainnet.zklighter.elliot.ai/api/v1"
WS_URLS = {VenueId.ARCUS: ARCUS_WS, VenueId.HYPERLIQUID: HL_WS, VenueId.LIGHTER: LIGHTER_WS}
KRAKEN_REST = "https://api.kraken.com/0/public"                  # public market data only (Sprint 5A peg feed)
TICK_MS = 250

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
    ticks: int = 0
    rest_reconciles: int = 0
    rest_reconcile_errors: int = 0
    last_error: str = ""
    sent_log: list[str] = field(default_factory=list)       # every client text frame (audit trail; capped)


class VenueSession:
    """One read-only websocket connection for one venue, driving that venue's adapter through the aggregator."""

    def __init__(self, venue: VenueId, aggregator: MultiVenueAggregator, clock: Clock, *, url: str | None = None,
                 store: Any = None, frame_tap: FrameTap | None = None, event_tap: EventTap | None = None,
                 backoff: Backoff | None = None, reconcile: "RestReconcile | None" = None,
                 extra_subscribes: tuple[dict[str, Any], ...] = ()) -> None:
        if venue not in aggregator.adapters:
            raise ValueError(f"aggregator has no adapter for {venue.name}")
        self.venue, self.agg, self.clock = venue, aggregator, clock
        self.adapter = aggregator.adapters[venue]
        self.url = url or WS_URLS[venue]
        self.store, self.frame_tap, self.event_tap = store, frame_tap, event_tap
        self.backoff = backoff or Backoff()
        self.stats = SessionStats()
        self.reconcile = reconcile
        self.extra_subscribes = tuple(extra_subscribes)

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
            for msg in self.extra_subscribes:
                await self._send(ws, msg)
            self._event("connected", self.url)
            last_ping = last_rx = last_tick = now
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            rtask = (asyncio.create_task(self.reconcile.run(self.clock, stop, queue, self._event),
                                         name=f"reconcile.{self.venue.value}")
                     if self.reconcile is not None else None)
            try:
                await self._loop(ws, stop, ka, queue, last_ping, last_rx, last_tick)
            finally:
                if rtask is not None:
                    rtask.cancel()
                    await asyncio.gather(rtask, return_exceptions=True)

    async def _loop(self, ws: Any, stop: asyncio.Event, ka: Any, queue: "asyncio.Queue[tuple[str, Any]]",
                    last_ping: int, last_rx: int, last_tick: int) -> None:
        while not stop.is_set():
            now = self.clock.now_ms()
            if now - last_tick >= TICK_MS:
                last_tick = now
                self.stats.ticks += 1
                await self._process(ws, self.agg.on_tick(self.venue))
            while not queue.empty():
                coin, body = queue.get_nowait()
                self.stats.rest_reconciles += 1
                await self._process(ws, self.agg.on_rest_snapshot(self.venue, coin, body))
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
        await self._process(ws, self.agg.on_message(self.venue, msg))

    async def _process(self, ws: Any, res: FeedResult) -> None:
        for out in res.outgoing:
            await self._send(ws, out)
        for kind, sym, detail in res.events:
            self._event(kind, f"{sym or '-'}: {detail}", "WARNING" if res.error else "INFO")
        if res.reconnect:
            self.stats.adapter_reconnects += 1
            raise ReconnectRequested("adapter requested a fresh connection")


RestFetch = Callable[[str], Awaitable[Any]]                      # coin -> decoded l2Book body


class RestReconcile:
    """Sprint 5A: periodic read-only REST book snapshots for one session (HL ``l2Book``). The comparison is pure
    (``HyperliquidAdapter.reconcile_snapshot``); this only schedules the POSTs and queues the bodies for the session
    loop (which owns the websocket and the reconnect decision)."""

    def __init__(self, coins: tuple[str, ...], fetch: RestFetch | None = None,
                 every_ms: int = HL_RECONCILE_EVERY_MS) -> None:
        self.coins, self.every_ms = coins, every_ms
        self.fetch = fetch or hl_l2book_fetcher()
        self.errors = 0
        self.fetched = 0

    async def run(self, clock: Clock, stop: asyncio.Event, queue: "asyncio.Queue[tuple[str, Any]]",
                  event: Callable[..., None]) -> None:
        if not self.coins:
            return
        gap = max(1, self.every_ms // len(self.coins))           # stagger the coins across the period
        await sleep_ms(stop, gap)
        i = 0
        while not stop.is_set():
            coin = self.coins[i % len(self.coins)]
            i += 1
            try:
                body = await self.fetch(coin)
                self.fetched += 1
                queue.put_nowait((coin, body))
            except asyncio.CancelledError:
                raise
            except Exception as exc:                              # noqa: BLE001 — REST failure never kills the feed
                self.errors += 1
                event("reconcile_fetch_failed", f"{coin}: {type(exc).__name__}: {exc}"[:300], "WARNING")
            await sleep_ms(stop, gap)


def hl_l2book_fetcher(url: str = "") -> RestFetch:
    """POST ``{"type": "l2Book", "coin": c}`` to the HL info endpoint (read-only, unauthenticated)."""
    target = url or HL_INFO

    async def fetch(coin: str) -> Any:
        async with aiohttp.ClientSession() as s:
            async with s.post(target, json={"type": "l2Book", "coin": coin},
                              timeout=aiohttp.ClientTimeout(total=REST_TIMEOUT_S)) as r:
                r.raise_for_status()
                return loads(await r.read())
    return fetch


class PegPoller:
    """Sprint 5A: Kraken public ``Ticker`` poll (30 s) into a pure :class:`PegFeed`. Never raises; a failure is a
    WARNING event + DEGRADED feed. ``fetch`` is injectable (offline tests)."""

    def __init__(self, feed: PegFeed, clock: Clock, *, fetch: Callable[[], Awaitable[Any]] | None = None,
                 event_tap: Callable[[str, str, str], None] | None = None) -> None:
        self.feed, self.clock = feed, clock
        self.fetch = fetch or kraken_ticker_fetcher()
        self.event_tap = event_tap
        self._seen = 0

    def _flush_events(self) -> None:
        for _ts, level, kind, detail in self.feed.events[self._seen:]:
            (log.warning if level == "WARNING" else log.info)("peg %s: %s", kind, detail)
            if self.event_tap is not None:
                self.event_tap(level, kind, detail)
        self._seen = len(self.feed.events)

    async def poll_once(self) -> None:
        try:
            body = await self.fetch()
        except asyncio.CancelledError:
            raise
        except Exception as exc:                                  # noqa: BLE001 — degrade, never crash
            self.feed.on_failure(f"{type(exc).__name__}: {exc}", self.clock.now_ms())
        else:
            self.feed.on_body(body, self.clock.now_ms())
        self._flush_events()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if self.feed.due(self.clock.now_ms()):
                await self.poll_once()
            await sleep_ms(stop, RECV_POLL_MS)


def kraken_ticker_fetcher(base: str = "") -> Callable[[], Awaitable[Any]]:
    """GET ``/0/public/Ticker?pair=USDCUSD,USDTUSD,USDGUSD`` (public market data, no key)."""
    url = f"{base or KRAKEN_REST}/Ticker?pair={kraken_ticker_query()}"

    async def fetch() -> Any:
        async with aiohttp.ClientSession() as s:
            return await _get_json(s, url)
    return fetch


class LiveTransport:
    """Runs one :class:`VenueSession` per configured venue until ``stop`` is set (per-venue fault isolation)."""

    def __init__(self, aggregator: MultiVenueAggregator, clock: Clock, *, store: Any = None,
                 frame_tap: FrameTap | None = None, event_tap: EventTap | None = None,
                 urls: dict[VenueId, str] | None = None, venues: tuple[VenueId, ...] | None = None,
                 backoff_factory: Callable[[], Backoff] | None = None,
                 reconcile: dict[VenueId, RestReconcile] | None = None,
                 extra_subscribes: dict[VenueId, list[dict[str, Any]]] | None = None) -> None:
        chosen = venues if venues is not None else tuple(aggregator.adapters)
        self.sessions = {v: VenueSession(v, aggregator, clock, url=(urls or {}).get(v), store=store,
                                         frame_tap=frame_tap, event_tap=event_tap,
                                         backoff=backoff_factory() if backoff_factory else None,
                                         reconcile=(reconcile or {}).get(v),
                                         extra_subscribes=tuple((extra_subscribes or {}).get(v, ()))) for v in chosen}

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


async def _get_json(session: aiohttp.ClientSession, url: str, timeout_s: int = REST_TIMEOUT_S) -> Any:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout_s)) as r:
        r.raise_for_status()
        return loads(await r.read())


async def _hl_info(session: aiohttp.ClientSession, body: dict[str, Any], timeout_s: int = REST_TIMEOUT_S) -> Any:
    async with session.post(HL_INFO, json=body, timeout=aiohttp.ClientTimeout(total=timeout_s)) as r:
        r.raise_for_status()
        return loads(await r.read())


async def public_get_json(url: str) -> Any:
    """Sprint 6B: one unauthenticated ``GET`` of an https URL (no headers beyond the defaults, no cookies, no body).
    Callers must have passed the URL through ``EnvironmentGuard.check_market_data_endpoint`` first."""
    if not url.startswith("https://") or "@" in url.split("/", 3)[2]:
        raise ValueError("public_get_json: https only, no credentials in the URL")
    async with aiohttp.ClientSession() as s:
        return await _get_json(s, url)


async def fetch_spec_bodies(clock: Clock, hl_dexes: tuple[str, ...] = ("", "io")) -> SpecBodies:
    """GET Arcus ``/v1/markets``, HL ``metaAndAssetCtxs`` (per dex) + ``spotMeta`` (collateral token names) and
    Lighter ``/orderBookDetails``. Read-only, unauthenticated."""
    async with aiohttp.ClientSession() as s:
        arcus, lighter, spot, *metas = await asyncio.gather(
            _get_json(s, f"{ARCUS_REST}/v1/markets"), _get_json(s, f"{LIGHTER_REST}/orderBookDetails"),
            _hl_info(s, {"type": "spotMeta"}),
            *[_hl_info(s, {"type": "metaAndAssetCtxs", **({"dex": d} if d else {})}) for d in hl_dexes])
    return SpecBodies(clock.now_ms(), arcus, dict(zip(hl_dexes, metas)), spot, lighter)


# Entropy is the Hyperliquid HIP-3 perp dex ``io`` (perpDexs fullName EntropyIO). Same dex ``fetch_spec_bodies`` requests.
ENTROPY_DEX = "io"
UNIVERSE_TIMEOUT_S = 60
_UNIVERSE_INFO_TYPES = frozenset({"metaAndAssetCtxs", "spotMeta", "perpDexs"})


@dataclass(frozen=True)
class IsolatedBody:
    """One public read. ``error`` is set when that call failed; the other calls are unaffected."""
    source_url: str
    body: Any | None
    error: str | None


@dataclass(frozen=True)
class MarketUniverseBodies:
    """Phase 12: Arcus /v1/markets, Entropy dex io meta, spotMeta, perpDexs, Lighter orderBookDetails."""
    fetched_ms: int
    arcus: IsolatedBody
    entropy_meta: IsolatedBody
    entropy_spot_meta: IsolatedBody
    entropy_perp_dexs: IsolatedBody
    lighter: IsolatedBody


def _info_source(body: dict[str, Any]) -> str:
    return f"POST {HL_INFO} {json.dumps(body, separators=(',', ':'))}"


def _error_text(exc: Exception) -> str:
    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    return text if len(text) <= 500 else text[:500] + "..."


async def _isolated(source_url: str, call: Callable[[], Awaitable[Any]]) -> IsolatedBody:
    try:
        return IsolatedBody(source_url, await call(), None)
    except Exception as exc:
        return IsolatedBody(source_url, None, _error_text(exc))


async def fetch_market_universe_bodies(clock: Clock) -> MarketUniverseBodies:
    """Concurrent unauthenticated reads of the three public market lists.

    Arcus ``GET /v1/markets``, Lighter ``GET /orderBookDetails`` (no filter, so perps and spot), and
    Hyperliquid ``info`` for Entropy dex ``io`` (``metaAndAssetCtxs``), ``spotMeta`` (collateral token
    name) and ``perpDexs`` (dex full name). A failed call is recorded on that body and does not cancel
    the others. No credentials and no order entry.
    """
    arcus_url = f"{ARCUS_REST}/v1/markets"
    lighter_url = f"{LIGHTER_REST}/orderBookDetails"
    meta_body = {"type": "metaAndAssetCtxs", "dex": ENTROPY_DEX}
    spot_body = {"type": "spotMeta"}
    dex_body = {"type": "perpDexs"}
    for body in (meta_body, spot_body, dex_body):
        if body["type"] not in _UNIVERSE_INFO_TYPES:
            raise ValueError("refusing info type")
    async with aiohttp.ClientSession() as session:
        arcus, lighter, meta, spot, dexs = await asyncio.gather(
            _isolated(arcus_url, lambda: _get_json(session, arcus_url, UNIVERSE_TIMEOUT_S)),
            _isolated(lighter_url, lambda: _get_json(session, lighter_url, UNIVERSE_TIMEOUT_S)),
            _isolated(_info_source(meta_body), lambda: _hl_info(session, meta_body, UNIVERSE_TIMEOUT_S)),
            _isolated(_info_source(spot_body), lambda: _hl_info(session, spot_body, UNIVERSE_TIMEOUT_S)),
            _isolated(_info_source(dex_body), lambda: _hl_info(session, dex_body, UNIVERSE_TIMEOUT_S)))
    return MarketUniverseBodies(clock.now_ms(), arcus, meta, spot, dexs, lighter)


# Phase 14 public books. Gaps keep each venue serial so a full-universe scan stays under the published
# REST budgets: Lighter anonymous 60 requests / minute (phase0 REST_PACING_MS), HL l2Book weight 2
# inside the 1200 weight / minute info budget. The seconds conversion below is a timeout, never a price.
_SCAN_GAP_MS = {"arcus": 100, "entropy": 200, "lighter": 1_100}
_SCAN_VENUES = ("arcus", "entropy", "lighter")


@dataclass(frozen=True)
class BookFetch:
    """One public top-of-book read. ``error`` isolates that symbol; other symbols still return."""
    exchange: str
    symbol: str
    source_url: str
    body: Any | None
    error: str | None
    recv_ms: int


async def fetch_lighter_order_book_details() -> IsolatedBody:
    """Unauthenticated ``GET /orderBookDetails`` so a scan can resolve ``symbol -> market_id``."""
    url = f"{LIGHTER_REST}/orderBookDetails"
    async with aiohttp.ClientSession() as session:
        return await _isolated(url, lambda: _get_json(session, url, UNIVERSE_TIMEOUT_S))


async def _fetch_one_book(session: aiohttp.ClientSession, clock: Clock, exchange: str, symbol: str,
                          market_id: int | None, depth_levels: int | None = None) -> BookFetch:
    url = ""
    try:
        if depth_levels is not None and (
                isinstance(depth_levels, bool) or not isinstance(depth_levels, int)
                or depth_levels < 1 or depth_levels > 100):
            return BookFetch(exchange, symbol, "", None, "depth levels must be 1..100", clock.now_ms())
        if exchange == "arcus":
            quoted = url_quote(symbol, safe="-._")
            if depth_levels is None:
                url = f"{ARCUS_REST}/v1/bbo/{quoted}"
            else:
                url = f"{ARCUS_REST}/v1/l2OrderBook/{quoted}?nLevels={depth_levels}"
            body = await _get_json(session, url, REST_TIMEOUT_S)
        elif exchange == "entropy":
            url = f"POST {HL_INFO} l2Book"
            body = await _hl_info(session, {"type": "l2Book", "coin": symbol}, REST_TIMEOUT_S)
        elif exchange == "lighter":
            if isinstance(market_id, bool) or not isinstance(market_id, int) or market_id < 0:
                return BookFetch(exchange, symbol, "", None, "lighter market_id missing", clock.now_ms())
            limit = 1 if depth_levels is None else depth_levels
            url = f"{LIGHTER_REST}/orderBookOrders?market_id={market_id}&limit={limit}"
            body = await _get_json(session, url, REST_TIMEOUT_S)
        else:
            return BookFetch(exchange, symbol, "", None, f"unknown exchange {exchange}", clock.now_ms())
        return BookFetch(exchange, symbol, url, body, None, clock.now_ms())
    except Exception as exc:
        return BookFetch(exchange, symbol, url, None, _error_text(exc), clock.now_ms())


async def _scan_venue(session: aiohttp.ClientSession, clock: Clock, exchange: str,
                      jobs: list[tuple[str, int | None]], depth_levels: int | None = None) -> list[BookFetch]:
    gap = _SCAN_GAP_MS[exchange]
    out: list[BookFetch] = []
    for index, (symbol, market_id) in enumerate(jobs):
        if index:
            await asyncio.sleep(gap / 1000)
        fetched = await _fetch_one_book(session, clock, exchange, symbol, market_id, depth_levels)
        if fetched.error and "429" in fetched.error:
            await asyncio.sleep(gap / 1000)
            fetched = await _fetch_one_book(session, clock, exchange, symbol, market_id, depth_levels)
        out.append(fetched)
    return out


async def fetch_scan_books(clock: Clock, jobs: tuple[tuple[str, str, int | None], ...]) -> tuple[BookFetch, ...]:
    """Public Arcus BBO, Entropy ``l2Book``, and Lighter ``orderBookOrders``. No credentials and no orders.

    ``jobs`` are ``(exchange, symbol, market_id)``. ``market_id`` is used only for Lighter.
    Venues run together. Inside one venue, requests are serial with ``_SCAN_GAP_MS``.
    """
    grouped: dict[str, list[tuple[str, int | None]]] = {name: [] for name in _SCAN_VENUES}
    unknown: list[BookFetch] = []
    for exchange, symbol, market_id in jobs:
        if exchange not in grouped:
            unknown.append(BookFetch(exchange, symbol, "", None, f"unknown exchange {exchange}", clock.now_ms()))
            continue
        grouped[exchange].append((symbol, market_id))
    if not any(grouped.values()):
        return tuple(unknown)
    async with aiohttp.ClientSession() as session:
        batches = await asyncio.gather(*[
            _scan_venue(session, clock, exchange, grouped[exchange]) for exchange in _SCAN_VENUES])
    out: list[BookFetch] = []
    for batch in batches:
        out.extend(batch)
    out.extend(unknown)
    return tuple(out)


async def fetch_depth_books(clock: Clock, jobs: tuple[tuple[str, str, int | None], ...],
                            n_levels: int = 20) -> tuple[BookFetch, ...]:
    """Public L2 snapshots for an executable-size walk. No credentials and no orders.

    Arcus ``GET /v1/l2OrderBook/{market}``, Entropy ``l2Book``, Lighter ``orderBookOrders``.
    Same per-venue spacing as :func:`fetch_scan_books`. ``n_levels`` is 1..100.
    """
    grouped: dict[str, list[tuple[str, int | None]]] = {name: [] for name in _SCAN_VENUES}
    unknown: list[BookFetch] = []
    for exchange, symbol, market_id in jobs:
        if exchange not in grouped:
            unknown.append(BookFetch(exchange, symbol, "", None, f"unknown exchange {exchange}", clock.now_ms()))
            continue
        grouped[exchange].append((symbol, market_id))
    if not any(grouped.values()):
        return tuple(unknown)
    async with aiohttp.ClientSession() as session:
        batches = await asyncio.gather(*[
            _scan_venue(session, clock, exchange, grouped[exchange], n_levels) for exchange in _SCAN_VENUES])
    out: list[BookFetch] = []
    for batch in batches:
        out.extend(batch)
    out.extend(unknown)
    return tuple(out)


__all__ = ["ARCUS_WS", "ENTROPY_DEX", "HL_WS", "KRAKEN_REST", "LIGHTER_WS", "Backoff", "BookFetch", "IsolatedBody",
           "LiveTransport", "MarketUniverseBodies", "PegPoller", "ReconnectRequested", "RestReconcile",
           "SessionStats", "SpecBodies", "VenueSession", "fetch_depth_books", "fetch_lighter_order_book_details",
           "fetch_market_universe_bodies", "fetch_scan_books", "fetch_spec_bodies", "hl_l2book_fetcher",
           "kraken_ticker_fetcher", "sleep_ms"]
