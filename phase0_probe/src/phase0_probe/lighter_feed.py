"""Sprint 3A — Lighter READ-ONLY WebSocket feed: ``order_book/{id}``, ``trade/{id}`` and ``market_stats/{id}`` for a
set of markets multiplexed on ONE public connection (docs: 50 connections / 1000 subscriptions / 200 client messages
per minute per IP, developers/reference/rate-limits.md). Nothing is authenticated or signed; no transaction channel
is ever used.

Behaviour (api/websocket.md):
* keepalive: the server closes a socket that sent no frame for 2 minutes. We rely ONLY on native WebSocket ping
  frames (``websockets`` ``ping_interval``), which "don't count" toward the per-minute message limit; the JSON
  ``{"type": "ping"}`` message (which does count) is never sent.
* continuity: ``begin_nonce == previous nonce`` per market (see lighter_book.py). A gap (or a crossed / malformed
  book) invalidates ONLY that market's book and re-requests a fresh snapshot with ``unsubscribe`` + ``subscribe``
  (verified live: ``unsubscribed`` ack, then a new ``subscribed/order_book`` snapshot; a plain second ``subscribe``
  is rejected with error 30003 "Already Subscribed"). Updates that arrive before the new snapshot are dropped.
  More than ``RESUB_LIMIT`` resubscriptions within ``RESUB_WINDOW_MS`` -> full reconnect (fresh snapshots for all).
* errors arrive as ``{"error": {"code", "message"}}`` without ``type`` / ``channel`` (observed: 30003, 30005).
* watchdog: no frame at all for ``LIGHTER_WATCHDOG_MS`` -> reconnect. Reconnects use ``feeds.Backoff``
  (1 s doubling to 30 s with jitter, reset after 60 s stable), exactly like the Arcus / HL feeds.
* the trade channel is only COUNTED (frames per market, liveness); trade prices are never read.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import websockets

from phase0_probe.book import BookIntegrityError, OrderBook
from phase0_probe.dec import D_opt, loads, now_ms
from phase0_probe.feeds import CONN_ERRORS, PAYLOAD_ERRORS, Backoff, EventSink, FeedStats, FeedWatchdog, sleep_or_stop
from phase0_probe.lighter import LIGHTER_WS, ws_funding_pct_to_hourly
from phase0_probe.lighter_book import LighterNonceGap, lighter_apply_snapshot, lighter_apply_update

log = logging.getLogger("phase0.lighter")
VENUE = "lighter"
PING_INTERVAL_S = 20          # native ping frame every 20 s (server limit: some frame at least every 120 s)
PING_TIMEOUT_S = 20           # no pong within 20 s -> websockets closes the socket -> reconnect
LIGHTER_WATCHDOG_MS = 30_000
RESUB_LIMIT = 5
RESUB_WINDOW_MS = 60_000
CHANNELS = ("order_book", "trade", "market_stats")


class ResubscribeStorm(Exception):
    """Too many per-market resubscriptions in a short window: reconnect the whole socket."""


@dataclass
class LighterMarketState:
    market_id: int
    symbol: str
    book: OrderBook
    awaiting_snapshot: bool = True
    gaps: int = 0
    resubscribes: int = 0
    integrity_errors: int = 0
    dropped_while_resyncing: int = 0
    updates: int = 0
    trade_frames: int = 0
    stats_frames: int = 0
    engine_lag_ms: int | None = None        # recv − order_book.last_updated_at (µs -> ms), clock offset NOT removed
    index_price: Decimal | None = None
    mark_price: Decimal | None = None
    funding_current_hourly: Decimal | None = None    # market_stats.current_funding_rate (estimate of next payment)
    funding_last_hourly: Decimal | None = None       # market_stats.funding_rate (last payment)
    stats_ms: int | None = None


@dataclass
class LighterFeedStats(FeedStats):
    sent_messages: list[str] = field(default_factory=list)     # every client text frame (audit: never a JSON ping)


class LighterFeed:
    def __init__(self, markets: dict[int, str], sink: EventSink, url: str = LIGHTER_WS,
                 channels: tuple[str, ...] = CHANNELS) -> None:
        self.url, self.sink, self.channels = url, sink, channels
        self.markets = {mid: LighterMarketState(mid, sym, OrderBook(VENUE, sym)) for mid, sym in markets.items()}
        self.stats = LighterFeedStats()
        self.backoff = Backoff()
        self._resub_times: list[int] = []

    # ------------------------------------------------------------------ outgoing messages (pure)
    def subscribe_messages(self) -> list[dict[str, Any]]:
        return [{"type": "subscribe", "channel": f"{ch}/{mid}"} for mid in self.markets for ch in self.channels]

    def _resubscribe(self, st: LighterMarketState, now: int, reason: str) -> list[dict[str, Any]]:
        st.book.invalidate()
        st.awaiting_snapshot = True
        st.resubscribes += 1
        self._resub_times = [t for t in self._resub_times if now - t < RESUB_WINDOW_MS] + [now]
        self.sink(VENUE, st.symbol, "resubscribe", reason[:300])
        if len(self._resub_times) > RESUB_LIMIT:
            raise ResubscribeStorm(f"{len(self._resub_times)} resubscriptions within {RESUB_WINDOW_MS} ms")
        ch = f"order_book/{st.market_id}"
        return [{"type": "unsubscribe", "channel": ch}, {"type": "subscribe", "channel": ch}]

    def invalidate_all(self) -> None:
        for st in self.markets.values():
            st.book.invalidate()
            st.awaiting_snapshot = True

    # ------------------------------------------------------------------ incoming (pure apart from sink)
    def handle(self, msg: dict[str, Any], recv: int) -> list[dict[str, Any]]:
        """Apply one decoded frame; returns client messages to send (resubscriptions). Never raises for a single
        market's bad data (that market is resynchronised); raises ResubscribeStorm on a resubscribe storm."""
        self.stats.frames += 1
        if "error" in msg and "type" not in msg:
            self.stats.extra["server_errors"] = self.stats.extra.get("server_errors", 0) + 1
            self.sink(VENUE, None, "server_error", json.dumps(msg, default=str)[:300])
            return []
        typ, ch = msg.get("type"), msg.get("channel")
        if not isinstance(typ, str) or not isinstance(ch, str) or ":" not in ch:
            return []                                                    # connected / unsubscribed acks etc.
        name, _, idx = ch.partition(":")
        try:
            st = self.markets.get(int(idx))
        except ValueError:
            return []
        if st is None:
            return []
        st.book.last_msg_ms = recv
        exch = msg.get("timestamp") if isinstance(msg.get("timestamp"), int) else None
        if name == "order_book":
            if typ not in ("subscribed/order_book", "update/order_book"):
                return []                                                # e.g. our own "unsubscribed" ack
            ob = msg.get("order_book")
            try:
                if not isinstance(ob, dict):
                    raise TypeError("order_book payload missing")
                if typ == "subscribed/order_book":
                    lighter_apply_snapshot(st.book, st.market_id, ob, recv, exch)
                    st.awaiting_snapshot = False
                    self.sink(VENUE, st.symbol, "snapshot", f"nonce={st.book.last_seq}")
                else:
                    if st.awaiting_snapshot:
                        st.dropped_while_resyncing += 1
                        return []
                    lighter_apply_update(st.book, st.market_id, ob, recv, exch)
                    st.updates += 1
                lu = ob.get("last_updated_at")
                if isinstance(lu, int) and not isinstance(lu, bool):
                    st.engine_lag_ms = recv - lu // 1000
            except LighterNonceGap as exc:
                st.gaps += 1
                self.stats.gaps += 1
                return self._resubscribe(st, recv, f"gap: {exc}")
            except BookIntegrityError as exc:
                st.integrity_errors += 1
                self.stats.integrity_errors += 1
                return self._resubscribe(st, recv, f"integrity: {exc}")
            except PAYLOAD_ERRORS as exc:
                self.stats.extra["payload_errors"] = self.stats.extra.get("payload_errors", 0) + 1
                return self._resubscribe(st, recv, f"payload: {type(exc).__name__}: {exc}")
        elif name == "trade":
            st.trade_frames += 1
        elif name == "market_stats":
            ms = msg.get("market_stats")
            if isinstance(ms, dict):
                st.stats_frames += 1
                st.index_price = D_opt(None if ms.get("index_price") is None else str(ms["index_price"]))
                st.mark_price = D_opt(None if ms.get("mark_price") is None else str(ms["mark_price"]))
                st.funding_current_hourly = ws_funding_pct_to_hourly(ms.get("current_funding_rate"))
                st.funding_last_hourly = ws_funding_pct_to_hourly(ms.get("funding_rate"))
                st.stats_ms = recv
        return []

    # ------------------------------------------------------------------ connection loop
    async def _send(self, ws: Any, msgs: list[dict[str, Any]]) -> None:
        for m in msgs:
            text = json.dumps(m)
            self.stats.sent_messages.append(text)
            await ws.send(text)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self._session(stop)
            except ResubscribeStorm as exc:
                self.stats.extra["resubscribe_storms"] = self.stats.extra.get("resubscribe_storms", 0) + 1
                self.sink(VENUE, None, "resubscribe_storm_reconnect", str(exc))
            except FeedWatchdog as exc:
                self.stats.extra["watchdog_reconnects"] = self.stats.extra.get("watchdog_reconnects", 0) + 1
                self.sink(VENUE, None, "watchdog_reconnect", str(exc))
            except CONN_ERRORS as exc:
                self.sink(VENUE, None, "conn_error", f"{type(exc).__name__}: {exc}")
            except PAYLOAD_ERRORS as exc:
                self.stats.extra["payload_errors"] = self.stats.extra.get("payload_errors", 0) + 1
                self.sink(VENUE, None, "payload_error", f"{type(exc).__name__}: {exc}")
            self.invalidate_all()
            self._resub_times.clear()
            if stop.is_set():
                break
            self.stats.reconnects += 1
            await sleep_or_stop(stop, self.backoff.next_delay_ms(now_ms()))

    async def _session(self, stop: asyncio.Event) -> None:
        async with websockets.connect(self.url, max_size=2 ** 24, ping_interval=PING_INTERVAL_S,
                                      ping_timeout=PING_TIMEOUT_S, open_timeout=15) as ws:
            self.backoff.connected(now_ms())
            self.invalidate_all()
            await self._send(ws, self.subscribe_messages())
            self.sink(VENUE, None, "connected", self.url)
            last_rx = now_ms()
            while not stop.is_set():
                if now_ms() - last_rx >= LIGHTER_WATCHDOG_MS:
                    raise FeedWatchdog(f"no frame for {now_ms() - last_rx} ms (watchdog {LIGHTER_WATCHDOG_MS} ms)")
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1)
                except asyncio.TimeoutError:
                    continue
                last_rx = now_ms()
                out = self.handle(loads(raw), last_rx)
                if out:
                    await self._send(ws, out)
